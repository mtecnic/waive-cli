# ramp Architecture (v2)

> **Historical map.** Counts and file lists below are of their time. What is actually
> built, every deliberate deviation, and the measured known debt live in
> [`docs/CURRENT.md`](docs/CURRENT.md). Where this document and CURRENT.md disagree,
> CURRENT.md and the source win.

**Real Agents Maximizing Productivity** — a local-first agent harness for coding and
systems work. Everything speaks the OpenAI-compatible API, so a local vLLM box and a
hosted provider travel the same code path, and adding a provider is a URL.

This document describes the code as it existed when it was written, not a system we
intend to build. The v1 document (CLIIDE2) was a design spec; this is a map of the
territory.

- Python 3.11–3.13, asyncio throughout
- Default suite is hermetic (`-m "not live"`); live-endpoint tests are marker-gated
- Exact-pinned dependencies (pyproject.toml, design principle 9)
- MIT license

---

## Design Principles

1. **Local LLM first.** Ollama, llama.cpp, vLLM, LM Studio all speak
   OpenAI `/v1/chat/completions`. Discovery, streaming, and fallback treat them
   identically. `max_model_len` comes from the server, never hardcoded.

2. **Auto-discovery, then role assignment.** Give it a network and it finds the
   servers; `ramp scan --auto` goes further and proposes *who does what* — see
   §1. The fleet is the product's first-class assumption, not an afterthought.

3. **Narrow waist, wide edges.** A small core (loop, store, registry) extended by
   tools → tool packs → skills → hooks → MCP → CLI. Tools self-register; there is no
   central manifest to forget to update.

4. **Durable before action.** Tool calls are recorded to the durable inbox before
   side effects begin and settled after. A crash between the two leaves a row that
   recovery reports, not a silent gap.

5. **Event-driven UI.** The agent loop publishes typed events; the UI subscribes.
   Nothing in the loop imports the TUI, and nothing in the TUI drives the loop. That
   decoupling is what lets ramp run headless, under cron, in CI, and in a broken TUI.

6. **Actor-isolated sessions.** Each session is an async actor that owns its history
   and cancellation token. Commands in on a queue, events out on another. No locks in
   the hot path.

7. **Prompt cache as invariant.** The system prompt is built once per conversation
   and frozen. The one part of a request allowed to change every turn is the per-turn
   notes channel (`agent/notes.py`).

8. **Budget in one place.** Every send site asks the same `Budget` object whether a
   request fits, instead of each answering for itself. Context overflow is a measured
   number, not a `len(text) // 4` guess.

9. **Supply-chain hardened.** Exact-pinned deps with a policy comment on every pin,
   lazy installs for optional document parsers, and `util/install.py` that names the
   exact install command that fixes *this* environment when something is missing.

10. **Permissions from day one.** Wildcard rules with most-specific-wins resolution,
    presets as the fallback policy, session grants, and a plan mode that withholds
    every mutating tool — while still allowing read-only shell.

11. **Tell the model, never take the decision.** The doom-loop detector, error
    escalation, and budget trimming all *report* to the model or user. ramp does not
    silently second-guess the model with hidden state.

12. **Document the scar tissue.** Comments in this codebase explain why things are the
    way they are, usually by naming the previous failure. If a comment says
    "the previous implementation did X and it cost Y", believe it — it is a load
    bearing lesson, and the `tests/test_*_lessons.py` modules pin several of them.

---

## Runtime Model

```
┌──────────────────────────────────────────────────────────┐
│                     User (TUI or CLI)                    │
│  Textual TUI with slash commands — or headless renderer  │
└───────────────────────┬──────────────────────────────────┘
                        │ typed events in / commands out
┌───────────────────────▼──────────────────────────────────┐
│               SessionActor (one per session)             │
│  - Owns history, cancellation token, turn state          │
│  - Commands via asyncio.Queue; events published out      │
│  - Budget checks at every send site                      │
└──────┬───────────────┬───────────────┬───────────────────┘
       ▼               ▼               ▼
┌────────────┐  ┌─────────────┐  ┌──────────────────────┐
│ AgentLoop  │  │ ToolRegistry│  │ SessionStore (SQLite)│
│ prompt→LLM │  │ 17 builtins │  │ FTS5 + durable inbox │
│ →tools→... │  │ + MCP tools │  │ + checkpoints        │
└──────┬─────┘  └──────┬──────┘  └──────────────────────┘
       ▼               ▼
┌──────────────────────────────────────────────────────────┐
│                     Shared Services                      │
│ ProviderRegistry · FallbackChain · Discovery+Scan+Assign │
│ PermissionManager · Hooks · SkillManager · CronScheduler │
│ MemoryStore · ContextBuilder · Diagnostics · Archive     │
└──────────────────────────────────────────────────────────┘
```

Composition happens in exactly one place: `ramp/cli/runtime.py`. Every object is
constructed and wired there, which keeps the dependency graph legible and makes
wiring bugs visible at the root instead of scattered.

---

## Module Architecture

### 1. PROVIDER, SCAN, AND ROLE ASSIGNMENT (`ramp/provider/`)

Everything local speaks the OpenAI protocol, so protocol and framing are fixed.
What varies is *which endpoint, which model, and what it's for*.

**Files:**

```
provider/
  endpoint.py     # HTTP transport: URL, auth, timeouts, model-list parsing
  registry.py     # ProviderRegistry — turns "provider/model" into a request
  discovery.py    # AutoDiscovery + tcp_probe — health, /v1/models, /api/tags
  hosts.py        # Network seeding: ip neigh table, interfaces, sweep_range
  assign.py       # Role proposal: candidates -> conversation/subagent/compact
  fallback.py     # FallbackChain with health + cooldown tracking
  cache.py        # TTL disk cache of discovery results
  stream.py       # SSE parsing -> typed events (transport-free)
```

**Discovery** reads `ip neigh` for hosts that are known to exist, eliminates dead
ports with a TCP handshake before spending an HTTP round trip, and asks only
survivors for `/v1/models`. A whole /24 in well under a second. Common localhost
ports are also probed: 11434 (Ollama), 8080 (llama.cpp), 8000 (vLLM), 5173
(LM Studio).

**Role assignment** (`scan --auto`) answers the operator's three questions:
*what runs the conversation, what runs subagents, and what handles compaction.*
A short timed completion on every candidate model feeds the proposal: the largest
context window runs the conversation; a *different* box runs subagents so
delegation is actually parallel; the rest handles compaction. The assignment
explains itself and writes nothing until accepted. Every role keeps its own
ordered fallbacks, and `stale_refs` catches assignments pointing at endpoints
that no longer exist.

**Fallback rule (load-bearing):** failover may only happen *before the first
event of a turn has been yielded*. Once tokens have reached the caller, switching
mid-stream would corrupt the turn, so a downstream failure mid-stream is an error,
not a silent retry on another box.

**Streaming** (`stream.py`) consumes an async iterable of decoded SSE lines and
yields typed events: `TextDelta`, `ReasoningDelta`, `ToolCallStarted`, `ToolCall`,
`CompletionDone`. It is deliberately transport-free — that seam is where the
previous implementation broke, and the `tests/fixtures/sse/` corpus (truncated
tool args, malformed args, late tool name, parallel calls, mid-stream disconnect,
reasoning/text interleaving) is the regression wall in front of it. `Usage` is
extracted from the final chunk; a think-tag stripper handles providers that
stream reasoning inside content.

---

### 2. TOOL SYSTEM (`ramp/tool/`)

Typed, self-registering, permission-gated. A tool declares a Pydantic input model;
the registry validates before `run` is called, so implementations receive typed,
already-checked arguments.

**Files:**

```
tool/
  registry.py     # AST-based self-discovery + disk-memoised cache
  base.py         # ToolBase contract, ServiceGate, ToolContext, ToolResult
  schema.py       # Pydantic -> clean JSON Schema for function calling
  packs.py        # Toolsets: enable/disable tools in groups
  hooks.py        # User hooks around tool calls (from .ramp.yaml)
  readonly_shell.py  # Which shell commands are safe during plan mode

  builtin/        # 17 built-ins, one file each, self-registering:
  # read_file, write_file, patch, search_files, list_dir,
  # terminal, process, diagnostics, todo, memory,
  # session_search, skill, skill_write, delegate,
  # web_search, web_fetch, browser
```

**Self-discovery:** tools call `registry.register()` at module level; startup AST-
scans for which files contain that call and imports only those. Discovery results
are memoised on disk keyed by `(mtime_ns, size)`, so unchanged trees skip the scan.

**Service gates:** a tool declares a `check_fn`; it appears in the schema only when
the probe passes. Results are TTL-cached with a grace window so a flaky probe
doesn't strip a tool mid-conversation. A gate that fails *reports the install
command* (`util/install.py`) so the agent can act instead of guessing.

**Tool packs** make toolsets addressable: a profile can say "no shell in this
environment" without listing terminal, process, and every mutator.

**Hooks** let a project say "run the formatter after every edit" or "never let the
agent run `git push`" without forking ramp.

**Read-only shell** is the plan-mode unlock: `readonly_shell.py` classifies shell
command segments so a planning agent can run `git log` without `terminal` being
withheld wholesale. Anything that isn't provably read-only is refused with a
named reason.

**MCP** (`ramp/mcp/`): JSON-RPC 2.0 over stdio or HTTP, implemented directly rather
than via the `mcp` package — the surface ramp needs is small (initialize,
tools/list, tools/call). Responses are correlated by id through a reader task so
several calls can be in flight. MCP tools are wrapped so they're indistinguishable
from builtins at the loop: same base class, same permission gating, same error
types.

**Web tools** go through a Sorted instance (the search backend: broad crawl tier +
fresh news tier + curated local layer) — two plain HTTPS GETs, no API key.

---

### 3. AGENT LOOP (`ramp/agent/`)

One turn: prompt → model → tools → model → … → final text. The shape is
unremarkable; the details are where agents fail.

**Files:**

```
agent/
  loop.py         # AgentLoop — the ReAct loop (742 lines; the heart)
  doom_loop.py    # Repetition detection -> reminder, never a decision
  compaction.py   # Two-pass compaction (prefix + tail)
  checkpoint.py   # Git checkpoint before a turn's first mutating call
  notes.py        # Per-turn notes — the only mutable prompt region
  reasoning.py    # When the model should (not) think
  delegation.py   # Subagent spawning, read-only
  worktree.py     # Disposable git worktrees for writing subagents
  goal.py         # Goal-directed loops: keep working until done
  suggest.py      # Ghost-text suggestion for the next prompt
```

**What the loop insists on** (each was broken in the previous attempt):

- *Durability before side effects.* A tool call is admitted to the durable inbox
  before it executes and settled after.
- *Real cancellation.* The cancel token comes from the actor and is checked at
  every await boundary, including inside the stream. (Previously a fresh
  `asyncio.Event()` was constructed at the call site, so nothing could ever set it.)
- *Errors reach the model.* A tool call whose arguments fail to parse becomes a
  tool-result message explaining the problem, so the model reissues it. It is never
  executed with silently-emptied arguments.
- *Parallel execution.* Independent calls in one assistant turn run concurrently;
  results are re-ordered to match call order, because providers require tool-result
  messages to line up with their calls.

**Doom loop:** a model calling the same tool with the same arguments repeatedly is
stuck. The detector (window/threshold in `DEFAULT_THRESHOLDS`) *tells the model*
via notes and escalates to the user when it persists — it never takes the decision
to stop on the model's behalf.

**Compaction:** two passes because summarising synchronously at the moment the
window is full is exactly when the user can't wait. Pass 1 background-summarises
the prefix during normal turns; pass 2 summarises the recent tail at trigger time
and merges. A smaller compaction model is configurable — and on a fleet, it runs
on the box the scanner assigned to compaction.

**Checkpoints:** taken before the first mutating tool call of a turn, so any turn
can be undone wholesale (`ramp undo` previews and restores). This is what makes a
fuzzy edit tool acceptable to run at all.

**Reasoning budget:** measured on one 50-iteration turn: 38.1 minutes in the model,
0.2 minutes in tools. Round trips are the whole cost, and 438k characters of
reasoning were emitted in that one turn. `reasoning.py` controls thinking
frequency — and *withholds* it where it isn't wanted.

**Delegation — read vs write.** A read-only subagent shares the parent's
directory. A *writing* subagent gets its own git worktree (`worktree.py`), seeded
from the **working tree** rather than HEAD — uncommitted work is part of the
context. The diff applies back on finish. Two subagents on separate files both
land; two on the same file get a clean refusal, not a merge. Max depth 1.

**Goal loops** (`goal.py` + `cli/loop.py`): `max_iterations` bounds tool calls
inside one turn; `--until` re-prompts against a shell success condition. Repeat
modes cover retry-until-green and watch-and-react. These are the difference between
an agent you invoke and one you leave running.

---

### 4. SESSION AND CONVERSATION (`ramp/session/`)

SQLite via aiosqlite (a synchronous sqlite3 call in the event loop blocks every
other session in the process), FTS5 full-text search, durable inbox, and
checkpoints all in `store.py` (~1000 lines, the state backbone).

**Files:**

```
session/
  store.py        # SessionStore — CRUD, FTS5, durable inbox, checkpoints
  actor.py        # SessionActor — per-session asyncio actor
  message.py      # Message model: wire format is OpenAI's, stored form carries
                  # reasoning, token counts, timing, tool-error flags
  events.py       # Typed events the loop publishes and the UI subscribes to
  budget.py       # What a request will actually cost, in one place
  context.py      # Real token accounting (not len(text) // 4)
  images.py       # @screenshot.png -> attached image, not a filename
```

**Budget:** every send site asks `Budget` whether the request fits, measured
against the *server-reported* context window. This replaced a live session
logging 273 identical context overflows in five minutes. `schema_digest` keeps
tool-schema cost accounted for, and `trim_to_fit` trims with a rendered report.

**Images:** `@image.png` references in a prompt attach the file to the turn as a
data URL, so "why does this look wrong" is answerable. Eligibility checks keep
out-of-workspace and oversized files out with a named reason.

**Durable inbox semantics:** admit before execution, settle after. Inbox entries
carry a status and kind; recovery reports unexecuted rows rather than replaying
them blindly. Promoted entries become visible messages in order.

---

### 5. CONTEXT BUILDER (`ramp/context/`)

The system prompt is **built once per conversation and frozen** — the prompt-cache
invariant. Providers cache on a byte-identical prefix; a prompt that changes
between turns invalidates every cached byte of the conversation.

**Files:**

```
context/
  builder.py      # Assembles the frozen prompt (model hint, env block, etc.)
  prompt.py       # The prompt text itself — a product surface, not plumbing
  project.py      # Reads the conventions files the repo already carries
  workspace.py    # git status + shallow tree, so the agent starts oriented
  memory.py       # Persistent memory (plain markdown, human-readable)
  references.py   # @file reference expansion, inline, before the turn starts
  init_prompt.py  # Generates a project instruction file (no engine, no tool)
```

The prompt is treated as a product surface: behaviour is shaped by it more than by
any single module, and it's the most-read file in the codebase by model-hours.
Project instructions are read from the same conventions files other agents use, on
the principle that a project's rules shouldn't be restated per agent.

---

### 6. FILE OPERATIONS (`ramp/file/`)

The edit path is where a coding agent lives or dies.

**Files:**

```
file/
  patch.py        # Fuzzy find-and-replace: multiple strategies from exact
                  # through normalised to anchored-fuzzy
  write.py        # Write with syntax validation (both write AND patch)
  search.py       # ripgrep-backed content + filename search (rg is the
                  # dependency; fd is deliberately not used)
  concurrency.py  # Optimistic concurrency: file changed between read and edit
                  # -> stale-content error, not a silent clobber
  diagnostics.py  # ruff/pyright/tsc beyond syntax — the "check its own work" half
  documents.py    # docx/xlsx/pptx/rtf extraction (lazy optional deps)
  ignore.py       # .rampignore — gitignore syntax, keeps the agent out
  output_store.py # Large results written whole to disk; the model gets a path
```

**Patch strategy:** claimed nine strategies in v1; the reality is a ladder of
normalisation (trailing whitespace, indentation, inner whitespace, blank lines)
ending in anchored fuzzy match — with span tracking so the diff it reports is the
diff that happened.

**Validation runs after both write and patch** — the previous implementation
validated only on write, so the tool most likely to produce broken syntax
(the fuzzy patcher) was the one unvalidated.

**Diagnostics** is the largest v1 capability gap closed: syntax checking catches a
broken paren and nothing else; `diagnostics.py` runs the project's type checker
and linter and feeds the findings back as a tool result.

**Concurrency:** read-reason-edit is racy — the user's editor, a formatter, or a
build can touch the file in between. `FileStateCache` catches it and returns a
`StaleContentError` the model can recover from, rather than overwriting someone's
work.

---

### 7. TERMINAL AND SHELL (`ramp/terminal/`)

**Files:**

```
terminal/
  foreground.py   # run_command — start_new_session=True, bounded reads,
                  # clean termination
  background.py   # ProcessManager — detached spawn, output tails to file
  pty.py          # PTY execution for isatty() programs: REPLs, pagers
  env.py          # Shell state persistence across calls (cd, export, venv)
  timing.py       # Learned timeouts: how long a command took *here before*
```

**`start_new_session=True` is critical.** Without it the child shares the agent's
process group, and killing the group on timeout kills the agent itself.

**Environment persistence:** commands run in separate subprocesses, so `cd`,
`export`, and an activated venv normally evaporate between calls. `env.py` replays
shell state — with `is_secret()` matching variable *names* to keep credentials out
of the replay.

**Learned timeouts:** the timeout field says "seconds before killed" and offers
the model no prior. Across one recorded session it guessed badly repeatedly.
`timing.py` remembers how long a command took on this machine and derives a
sensible timeout from history instead.

**Subprocess hygiene** (`util/proc.py`): reaping a child is not the same as
releasing it — `wait()`/`communicate()` don't close the transport, and an open
transport at shutdown prints `RuntimeError: Event loop is closed` after the
program finished. The test suite turns exactly that class of leak into a failure
(pyproject `filterwarnings`).

---

### 8. CONFIGURATION (`ramp/config/`)

Layered, typed, self-documenting, and self-healing.

**Files:**

```
config/
  schema.py       # Pydantic model — validation and defaults only
  loader.py       # Layering: env (RAMP_) > CLI args > .ramp.yaml > profile > global
  profile.py      # Profiles scope everything stateful: sessions, skills,
                  # memory, cron, caches
  explain.py      # Human description of every configuration key
  write.py        # Surgical YAML write: change one setting without rewriting
                  # the file around it
  migrate.py      # v0 -> v1 schema migration on load
  recovery.py     # Corrupt config moves aside with a timestamp; ramp still boots
  preset.py       # Permission presets
```

A config file that fails to parse must not make ramp unstartable — the broken
layer is quarantined and loading proceeds without it. Migrations run before
validation so a renamed key never surfaces as "extra fields not permitted".

---

### 9. PERMISSIONS (`ramp/permission/`)

Resolution order for an `(action, resource)` pair:

1. a session grant remembered from an earlier "allow for this session"
2. the most *specific* matching wildcard rule
3. the preset policy

Most-specific-wins (not first-declared) is what keeps a broad `**/*.py: auto`
from swallowing a narrow `secrets/**: ask`. Plan mode withholds every mutating
tool and swaps `terminal` for the read-only classifier, so planning can still
investigate.

---

### 10. ERROR HANDLING (`ramp/error/`)

**Files:**

```
error/
  types.py        # ToolError vs LLMError — deliberately separate families
  classifier.py   # The ONLY place that knows httpx types or status codes
  retry.py        # Exponential backoff + jitter; takes a factory, not a coroutine
  escalation.py   # Persistent failure -> stop and ask (what, and the choices)
```

Two families, deliberately separate: a `ToolError` is always recoverable from the
loop's point of view (it's serialised back to the model as a tool result), while an
`LLMError` may be a provider/endpoint problem that failover handles. The
classifier is the single seam that maps raw exceptions and status codes onto
structured kinds; everything downstream reasons about kinds, not httpx.

Retry takes a *factory* because retrying requires building a fresh attempt each
time — passing a coroutine re-awaits a dead one.

---

### 11. TUI (`ramp/tui/`)

Textual 8.x. **Every Textual API used here was verified against the installed
version (8.2.8), not against v1's snippets, which were written for the 0.x
line.** That mismatch was the prior implementation's only logged crash.

**Files:**

```
tui/
  app.py          # RampApp — event subscription, turn rendering
  commands.py     # Slash commands: /model /mode /undo /diff /memory /plan ...
  dialogs.py      # Modal permission prompts and escalations (not typed y/n)
  input.py        # Prompt box: multiline paste, history, command discovery
  lane.py         # Activity lane — finished work folds to one line each
  phases.py       # What the model is doing right now, in two words
  presentation.py # Human-facing description of each tool call
  widgets.py      # Transcript widgets: diffs render as diffs
  markup.py       # Safe interpolation of model-derived text into markup
  modes.py        # The mode dial: one user-facing "how much may it do?" switch
  theme.py        # The one colour palette (replaces 83 hardcoded Rich names)
  splash.py       # The wordmark
```

The TUI is the *same* client as the CLI, not a worse one: switching models,
undo, compaction, and memory inspection are all commands inside it. Model-derived
text (filenames, shell commands, search patterns) is interpolated through
`markup.safe` — a path containing a markup tag is data, not a display directive.

---

### 12. CRON AND SCHEDULING (`ramp/cron/`)

Jobs defined in `job.py` (cron expressions via croniter, normalised), fired by a
tick-based scheduler that *compares the schedule against the current time* (the
prior implementation fired every job on every 30s tick), delivered by
`delivery.py` to three sinks because a 3am job printing to a terminal nobody is
watching has done nothing useful. Cron jobs run through the headless renderer,
which is what makes them real: full turns, tools, escalation — just no TUI.

---

### 13. ARCHIVE (`ramp/archive/`)

Getting conversations out of SQLite and onto durable media — and keeping secrets
out of the trip.

**Files:**

```
archive/
  format.py       # JSONL, one file per session, APPEND-ONLY (append first,
                  # record the cursor second — the reverse loses messages)
  exporter.py     # Cursor-based export
  redact.py       # Value-shape credential scan before anything leaves
  repo.py         # git side: init, commit, push. Nothing else. No rebase,
                  # no force, no merge.
```

Append-only is the whole design: a sync that rewrote each file would rewrite its
git blob every time. The redactor is the value-side companion to `env.py:
is_secret()` (the name-side). The git side is deliberately conservative — an
archive is append-only history, and a tool that quietly rewrote it would be worse
than the data loss it prevents.

---

## Data Flow: One Turn

```
user prompt
  -> references expanded (@file, @image attached)
  -> SessionActor admits prompt (durable inbox)
  -> ContextBuilder prompt (frozen) + notes (fresh)
  -> Budget: does it fit? (measured, server-reported window)
  -> ProviderRegistry resolves model (+ fallback chain)
  -> stream.py: SSE -> TextDelta / ReasoningDelta / ToolCallStarted / ToolCall
       |  (failover allowed only before the first event)
       v
  tool call:
    -> doom_loop check -> notes reminder if repeating
    -> checkpoint (if first mutating call this turn)
    -> permission resolve (session grant > specific rule > preset)
    -> hooks pre
    -> durable inbox: admit
    -> execute (parallel where independent, re-ordered on return)
    -> durable inbox: settle
    -> hooks post
    -> ToolResult -> back to the model (errors included, verbatim)
  -> turn complete: events published, inbox promoted, todo/notes updated
  -> suggest.py: ghost text for the next prompt
```

---

## Entry Points

```
ramp tui                    # interactive
ramp run "..."              # one prompt, headless-capable
ramp scan [--auto]          # discover endpoints, propose roles
ramp discover ip:port       # single-endpoint discovery
ramp config [set k=v]       # read/surgical-write effective config
ramp undo                   # checkpoint preview + restore
ramp init                   # generate a project instruction file
```

The headless path (`cli/headless.py`) is a first-class client: cron, scripts, CI,
and debugging the loop itself all run through it.

---

## Testing Posture

- **Hermetic by default**: `addopts = -m "not live"`. Ten tests that reach a real
  network service are marker-gated; a global outage must not make the suite red
  and say nothing about the code.
- **Order-independence enforced**: `pytest-randomly` shuffles every run; a suite
  that only passes in file order has hidden state in it, and shuffling is how
  that gets found.
- **Leaks are errors**: unraisable exceptions (the subprocess-transport-at-shutdown
  class of failure this codebase most scar tissue is about) and unawaited
  coroutines are promoted from warnings to test failures.
- **SSE fixture corpus**: adversarial stream fixtures (truncated, malformed,
  parallel, disconnected) with a generator script for new cases.
- **Lesson tests**: `test_lessons_marathon.py`, `test_lessons_milestone.py` — failures
  from prior iterations, pinned as regression tests.
- Strict mypy (`disallow_untyped_defs`), ruff with async-aware rules and
  every ignore justified in a comment.

---

## Dependencies (exact-pinned, supply-chain hardened)

`httpx`, `pydantic`, `pydantic-settings`, `textual`, `rich`, `typer`,
`shellingham`, `pyyaml`, `aiosqlite`, `aiofiles`, `croniter`, `python-dotenv`,
`typing-extensions`, `playwright` (browser tool; ~150 MB chromium on first use,
reported as an instruction rather than an import error).

Optional, deliberately not dependencies: `docx`, `openpyxl`, `pptx`, `striprtf`
— lazy-imported for document extraction; three libraries to read a file type most
projects don't contain is a bad trade for a lean tool, so ramp names the install
instead.

Dev: `pytest`, `pytest-asyncio`, `pytest-randomly`, `ruff`, `mypy`.

---

## Where This Differs From v1 (CLIIDE2)

| v1 said | Reality |
| --- | --- |
| `cliide2/` package names, 0.x Textual snippets | `ramp/` package; Textual 8.2.8, verified APIs |
| Nine patch strategies | A documented ladder of normalisation to anchored-fuzzy, with span tracking |
| Doom loop -> escalation at threshold 3 | Detector reminds the model via notes; escalation only on persistence |
| Token estimate `len(text)//4`, window hardcoded 32k | Measured accounting against server-reported `max_model_len` |
| "Scan common localhost ports" | Kernel-neighbour seeding + TCP pre-filter; a /24 in <1s |
| Model discovery only | `scan --auto` role assignment (conversation / subagent / compaction) |
| Subagents share the working directory | Writing subagents get git worktrees seeded from the working tree |
| Syntax validation on write only | Validation after write AND patch; diagnostics tool runs the project's checker |
| Cron tick fires every job | Schedule compared against the clock |
| Archive not specified | Append-only JSONL + credential redaction + conservative git |
| 17 tools named | 17 tools built, plus hooks, packs, read-only shell, .rampignore |
| Durable inbox replay on crash | Durable inbox *reports* unexecuted rows; no blind replay |

---

*Generated against the working tree at the 2026-08-24 iteration boundary.
When the code and this document disagree, the code wins and this document gets
patched — that is the v2 contract.*
