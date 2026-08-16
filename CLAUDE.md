# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Current state

This repo contains **design documents only** — no source code, no `pyproject.toml`, no tests, and it is not a git repository. The two files are the complete contents:

- `ARCH.md` — the target architecture for **CLIIDE2**, a local-first LLM-driven CLI IDE / coding agent. Module-by-module spec with concrete interfaces, SQLite schema, config schema, and directory layout.
- `COMPARATIVE_ANALYSIS.md` — the research behind `ARCH.md`: a pattern-by-pattern comparison of Grok Build (Rust/xAI), Hermes Agent (Python/Nous), and OpenCode (TypeScript/Bun), with the rationale for each design decision.

The directory is named `ramp` but the project in the docs is `cliide2`; treat `cliide2` as the package name unless told otherwise.

Everything below describes the *planned* system. When implementing, `ARCH.md` is the source of truth — read the relevant section before writing a module, and update `ARCH.md` when the implementation diverges.

## Planned commands (not yet runnable — nothing is implemented)

```bash
uv venv && uv pip install -e ".[dev]"   # setup
python -m cliide2                        # run TUI
pytest tests/ -v                         # tests
pytest tests/test_provider.py::test_name -v   # single test
ruff check cliide2/ && mypy cliide2/     # lint + typecheck
```

Target stack: Python 3.11–3.13, asyncio throughout, Pydantic for schemas, Textual for TUI, aiosqlite for storage, Typer for CLI, ripgrep shelled out for search. Dependencies are exact-pinned by policy (supply-chain hardening, from Hermes).

## Architecture — the parts that span modules

The core shape: **TUI ↔ (event bus) ↔ SessionActor ↔ {LLM, ToolRegistry, SessionStore}**, over a shared services layer.

**Everything is OpenAI-compatible.** Unlike the three reference projects, CLIIDE2 targets only local servers speaking `/v1/chat/completions` (Ollama, llama.cpp, vLLM, LM Studio). This collapses OpenCode's Protocol/Endpoint/Auth/Framing decomposition: Protocol and Framing are fixed, so "adding a provider" is just an endpoint URL + optional key. Do not add per-provider request translation.

**Auto-discovery replaces model registration.** Give the system an `IP:port` and it probes health → `/v1/models` → `/api/tags` fallback → caches to disk with TTL. `cliide2 scan` probes 11434/8080/8000/5173. `ProviderRegistry` holds a fallback chain and rotates on error with rate-limit cooldown tracking.

**Sessions are actors, not shared objects.** Each session is an asyncio task owning its own state, receiving `SessionCommand` on one queue and publishing typed `SessionEvent`s on another. The agent loop never touches the UI; the TUI only reacts to events. This is why there are no locks in the design — if you find yourself adding a mutex around session state, the actor boundary is being violated.

**Durability precedes side effects.** Tool calls are written to the `durable_inbox` table *before* execution and results recorded after; entries are "promoted" to visible messages only at safe boundaries. This is what makes crash-resume work, and it's the reason the loop is an explicit `while has_pending()` rather than a streaming callback chain.

**Tools self-register via AST discovery.** Each file in `tool/builtin/` calls `registry.register()` at import time; startup AST-scans for those calls and imports only matching modules, memoizing results in `~/.cliide2/cache/tool_discovery.json` keyed by `(mtime_ns, size)`. Adding a tool means adding a file — never a central manifest. Tools may declare a `check_fn` service gate (TTL-cached ~30s, with a 60s transient-failure grace window so a flaky probe doesn't strip a tool mid-conversation).

**The system prompt is frozen for a conversation's lifetime.** `ContextBuilder` assembles base prompt + memory + project context + skills + workspace snapshot once, and must stay byte-stable afterward to preserve prompt caching. Anything that changes per-turn belongs in messages, not the system prompt.

**Two layers of failure containment:** doom-loop detection (3 identical `(tool_name, args)` calls → escalate to user) and two-pass compaction (background prefix summarization during normal turns, tail summarization at the 85% context threshold).

**Config precedence**, highest first: env vars (`CLIIDE2_`) → CLI args → `.cliide2.yaml` in project root → profile config → `~/.cliide2/config.yaml` → defaults.

## Extension order ("narrow waist, wide edges")

When adding capability, work down this ladder and stop at the first rung that works: **skill (markdown) → plugin → MCP server → CLI command → new core tool**. A new built-in tool is the last resort, not the default. The core toolset is meant to stay small.

## Pattern provenance

`ARCH.md`'s closing table maps ~50 patterns to their source project and target module. When a design choice looks arbitrary, that table plus the matching section in `COMPARATIVE_ANALYSIS.md` usually explains it — check there before changing it.
