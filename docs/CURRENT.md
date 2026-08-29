# ramp — what is actually built

*The delta document. `ARCH.md` is the frozen 2026-08 design; this file records where
the build deviated, why, and what debt is known and deliberately unpaid. Amend this
file, never the spec. Verified against the tree on 2026-08-27 by a three-way audit
(spec conformance, simplicity drift, capability); re-verify numbers before trusting
them a season later.*

## Scorecard

| Measure | Value |
|---|---|
| ARCH pattern-table rows implemented | **43 / 50** (5 partial, 2 absent — all listed below) |
| Source | 28,320 LOC, 138 files, 17 packages (excl. vendored `ramp/skills/`) |
| Tests | ~2,000 across 71 files, hermetic + random order, both 3.11 and 3.12 |
| Built-in tools | 17 · slash commands 25 · CLI subcommands 34 · config keys 63 |
| Demonstrated capability | a 23k-line TypeScript/Three.js game, 317 passing vitest specs, built over 8 days at a 4.2% tool-error rate |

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
  `ramp run --plan [--execute]`. See `ramp/agent/plan.py`.
- **Unspecified packages that earned their place:** `archive/` (git conversation
  mirror), `browser/` (persistent Playwright session), plus ~47 module files the spec
  never named — the pattern table is the contract, not the file list.

## Partial and absent, honestly

- **#8 MCP — stdio only.** No HTTP/SSE transport despite `mcp/protocol.py`'s claim.
- **#18 — no epoch tracking.** `session/budget.py` owns "does it fit" instead.
- **#25 fuzzy patch — 7 of 9 strategies.** Line-ending normalisation is handled by
  `TextForm` upstream; comment-only matching was judged unworkable and deleted.
- **#39 — 16 of 17 error kinds.** `BEHAVIOR_UNSUPPORTED` never had a producer.
- **#49 session-scoped tool availability — accepted-but-unused parameter.**
  `tool/registry.py:175` takes the context so it *can* be session-scoped; today it
  gates permission-denied and plan-mode tools only.
- **#50 persistent async loops — absent.** One `asyncio.run` per CLI command. Nothing
  has needed the loop to outlive a command.
- **The plugin rung — struck.** The ladder is skill → MCP → CLI → core tool. MCP
  covers what plugins would have done; a fifth mechanism is a fifth thing to keep
  correct.

## Known debt (measured 2026-08-27, deliberately unfixed)

Recorded so the drift is on the books; the decision to leave code untouched was
explicit. The gates (`deadcode`/`duplication`/`uncalled`) pass — these are the shapes
they structurally cannot see.

1. **"How many chars per token" answered twice**: `session/context.py:23` (3.2) vs
   `cli/runtime.py:75` (3.0), both arguing "err low" independently.
2. **"Does this fit" answered in two units**: `session/budget.py` in tokens (the
   stated one place) vs `cli/runtime.py:_summary_budget` in characters — the latter's
   own comment names the risk while creating it.
3. **The mode dial lives in `tui/modes.py`** and headless code imports it
   (`cli/main.py:278`); `cli` ↔ `tui` is a bidirectional dependency broken by
   deferred imports rather than by design. 91% of all function-body `ramp.*` imports
   sit in `cli/main.py` (37) and `tui/commands.py` (33).
4. **Model-ref splitting done four ways**: `config/schema.py:resolve_model_ref` is
   the stated one place; `provider/registry.py:305`, `provider/assign.py:315` do
   their own `partition("/")`; three sites do `rsplit("/", 1)[-1]`.
5. **`SPILL_THRESHOLD` vs `tool.max_result_chars`**: same 32,000 declared in both
   `file/output_store.py:24` and `config/schema.py:239`; `skill.py:63` and
   `web.py:201` spill on the constant and silently ignore the config key.
6. **`delete` permission action is unreachable** — declared in all four presets,
   emitted by no tool.
7. **`skills.index_budget` is read by nobody** outside its declaration and help text.
8. **Superseded-but-honoured config keys (4)**: `model.fallback_chain`,
   `model.subagent`, `model.compaction_model`, `agent.doom_threshold` — each kept so
   old configs keep routing; each a second way to say something.
9. **Two front ends, ten concepts implemented twice** (`/undo` vs `ramp undo`,
   `/tools` vs `ramp tools`, …) with independent presentation above a shared core.
10. **Size concentration**: `cli/main.py` 1,793 LOC, `tui/app.py` 1,258,
    `session/store.py` 1,044 — 24% of the package in six files.

## Capability gaps (ranked; the top four are being addressed, the rest are named)

1. ~~Evals cannot fail~~ → corpus extended (TS build, wide refactor, delegation,
   goal-mode endurance) — see `evals/tasks.py`.
2. ~~The agent cannot look at an image it produced~~ → `ToolResult.images` +
   `read_file` on image files.
3. ~~Delegation's whole-diff veto~~ → per-file apply with a skip report.
4. ~~Todos die on resume~~ → persisted per session in the store.
5. **No code intelligence** (LSP, rename, find-references); `diagnostics` covers
   Python/TypeScript only.
6. **No PDF reading**; no notebook support.
7. **No way to ask the user a question** besides a permission prompt.
8. **No git tool** — the shell suffices (106 calls across all history), but nothing
   structures commit granularity; ramp's own git machinery (checkpoints, worktrees)
   is deliberately invisible to the model.
9. ~~Compaction discards long-horizon intent~~ → for plans, now a mechanism: an
   approved plan (via `exit_plan`) is re-injected as a per-turn note until its seeded
   task list completes — compaction-immune by construction. DEVLOG remains a
   convention for everything that is not a plan.
