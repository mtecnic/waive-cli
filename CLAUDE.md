# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

**ramp** — a local-first, LLM-driven CLI IDE and coding agent, implemented in Python against `ARCH.md`. All 13 architecture modules are built and wired; `ramp run` performs real multi-step coding work against a local model.

- `ARCH.md` — the specification. Module interfaces, SQLite schema, config schema, and a ~50-pattern table mapping each pattern to its target module.
- `COMPARATIVE_ANALYSIS.md` — the research behind it (Grok Build / Hermes / OpenCode). Consult when a design choice looks arbitrary.

## Commands

```bash
uv run pytest tests/ -q              # unit + integration (hermetic, ~10s)
uv run pytest -m live                # tests that hit a real LLM endpoint
uv run pytest tests/test_patch.py -q # one file
uv run ruff check ramp/ tests/ scripts/ evals/
uv run mypy ramp/
uv run python scripts/deadcode.py    # unreferenced-symbol sweep; must stay clean
uv run python evals/run.py           # agent task corpus against a live model
```

Running the agent:

```bash
ramp run "fix the failing tests"     # headless
ramp tui                             # interactive
ramp discover 192.168.86.24:8000     # probe an endpoint
ramp models | ramp tools | ramp sessions
ramp cron add <name> <prompt> -s daily
ramp mcp add <name> <command> [args...]
```

## Ground truth about the environment

Measured, not assumed — the build depends on these:

| | |
|---|---|
| Primary endpoint | `192.168.86.24:8000` — Qwen3.8-27B-NVFP4, **262144 context** |
| Secondary | `192.168.86.30:8000` — qwen3.6-27b / thinkingcap, 65536 |
| Server | vLLM 0.27.1 |
| Reasoning field | **`delta.reasoning`**, *not* `reasoning_content` |
| Exact token counts | `POST /tokenize` → `{count, max_model_len}` |
| Textual | **8.2.8**, not ARCH.md's 0.87.1 — `App.is_screen_active` does not exist |
| Absent | Ollama, `fd`, bun, Rust. ripgrep 14.1.0 is present and required |

**The SSE wire format** (recorded, in `tests/fixtures/sse/`):

```
delta.reasoning: "The" → " user is asking" → …      # thinking phase, NOT delta.content
delta.tool_calls: [{id, type, index:0, function:{name}}]
delta.tool_calls: [{index:0, function:{arguments:'{"path": "'}}]   # fragmented
delta.tool_calls: [{id, type, index:1, function:{name}}]           # second call
finish_reason: "tool_calls" → data: [DONE]
```

Two traps: a parser reading only `delta.content` sees **nothing** during reasoning; and calls are correlated by **`index`**, not array position.

## Architecture — what spans modules

**Everything is OpenAI-compatible**, so Protocol and Framing are fixed and "adding a provider" is a URL plus an optional key. Local endpoints and hosted APIs use one code path.

**Sessions are actors.** Each is an asyncio task owning its state, receiving `SessionCommand` on one queue and publishing typed `SessionEvent`s on another. There are no locks anywhere — if you reach for a mutex around session state, the actor boundary has been violated. The TUI and the headless renderer consume the *same* event stream.

**Durability precedes side effects.** Tool calls are written to `durable_inbox` as `executing` before they run. Recovery *reports* interrupted calls rather than replaying them — a half-finished write may already have landed. Proven by `tests/test_durability.py`, which SIGKILLs a real subprocess.

**The provider seam is the byte stream.** Tests feed recorded SSE bytes through the real parser. Never write a fake that sits *above* the parser and yields ready-made chunk objects — that is exactly how the previous attempt shipped three parser bugs.

**The system prompt is frozen** after the first build, for prompt-cache stability. Skills are selected from the first user message and then held fixed. Anything per-turn belongs in messages.

**Token counts are real**: `/tokenize` for the count, `max_model_len` for the window, and `TokenUsage.measured` records which numbers were measured so the UI can show `~`.

**Config precedence**, highest first: env (`RAMP_*`, `__` nests) → CLI args → `.ramp.yaml` → profile → `~/.ramp/config.yaml` → defaults. (Env above CLI is ARCH.md's stated order; `_LAYER_ORDER` in `config/loader.py` is the one place to change it.)

## Invariants that carry scar tissue

Each of these was a real, shipped bug in the prior attempt at this spec. Do not undo them:

1. **Malformed tool-call arguments never become `{}`.** They become a `ToolCall` carrying an error, surfaced to the model so it can reissue.
2. **`patch` strategies return character spans**, and one shared function does the splice. A strategy cannot report a position it did not find.
3. **Ambiguous edits raise**, never silently take the first match. Every failure path leaves the file byte-identical.
4. **`TextForm` captures BOM and line endings** before an edit and restores them after.
5. **Subprocesses spawn with `start_new_session=True`.** Without it, killing a timed-out command kills ramp.
6. **The permission handler is wired at the composition root.** An unwired "ask" denies, which makes `bash` unreachable in the default `dev` preset.
7. **The cancel token comes from the actor.** Never construct an `asyncio.Event()` at a call site.
8. **The AST discovery cache is checked *before* parsing.**
9. **Textual APIs are verified against the installed version**, never against ARCH.md's snippets.

## TUI

The transcript is a column of widgets (`tui/widgets.py`), not a flat log. That is
deliberate: a `RichLog` cannot render markdown, cannot expand tool output, and cannot
show a diff — so code blocks came out as literal fences and a failing test showed only
its first line.

- `AssistantMessage` is a `Markdown` widget; streamed text re-renders as it grows,
  because markdown cannot be rendered incrementally.
- `ToolOutput` is a `Collapsible`. Errors start expanded, long successes collapsed.
- `PromptInput` is a `TextArea`: multi-line, history on up/down, tab-completes slash
  commands. Its prompt history is `prompt_history` — `TextArea.history` is already the
  editor's own undo stack.
- `ENABLE_COMMAND_PALETTE = False`; Textual binds ctrl+p to its palette, which
  collided with plan mode and duplicated the footer entry.
- `tui/modes.py` is the one dial. Permission mode and plan mode are two switches
  internally, but a user is asking one question — how much may ramp do unasked — so
  the UI shows one badge. `modes.current()` reads the dial back off the switches, and
  a test asserts every mode round-trips. shift+tab cycles least→most autonomous and
  wraps at the *safe* end, never one keystroke past AUTO.

Textual 8.x `Static` does not expose its content back, so widgets keep their text on
themselves (`notice_text`, `prompt_text`, `body_text`, `last_text`) for tests.

## Working here

- Every module needs a *behavioural* test — one that exercises what the module is for, not that objects construct.
- `scripts/deadcode.py` must stay clean. Speculative code is deleted, not committed.
- Exercise new work against `192.168.86.24:8000`, not a mock. Mocks are for adversarial edge cases and sit *below* the parser.
- `evals/run.py` is the regression signal for prompt and loop changes; results append to `evals/results.jsonl`.

## Extension order ("narrow waist, wide edges")

Skill (markdown) → plugin → MCP server → CLI command → new core tool. A new built-in tool is the last resort.
