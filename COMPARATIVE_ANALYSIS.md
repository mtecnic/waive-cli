# Comparative Analysis: Grok Build vs Hermes Agent vs OpenCode
## Framework Foundation for CLIIDE2

## Overview

| Aspect | Grok Build (xAI) | Hermes Agent (Nous) | OpenCode (anomalyco) |
|--------|----------------|---------------------|---------------------|
| Language | Rust (Edition 2024) | Python 3.11-3.13 | TypeScript (Bun) |
| Build | Cargo workspace (~95 crates) | setuptools + uv | Bun monorepo (Turborepo, 32 pkgs) |
| Runtime | Compiled binary (`grok`) | Python interpreter | Bun |
| Structure | TUI + headless/stdio + relay | CLI + Gateway + Plugins | Monorepo (V1 + V2 agent loop) |
| Model Access | Direct LLM API calls | Gateway (model router) | LLM package (route decomposition) |
| Tool Protocol | Built-in + MCP servers | Custom JSON tool defs | Custom tool registry (Effect Schema) |
| State | In-memory + local files | SQLite + YAML config | SQLite + Drizzle ORM + JSON |
| UI | TUI (Ratatui) + headless | CLI (TUI) + Desktop app | TUI (SolidJS) + Web + Desktop |
| Key Diff | Rust performance, MCP-native | Skills, memory, cron, delegation | Effect FP, typed schemas, durable V2 |
| Stars/Scale | New from xAI | Mature (~829MB repo) | Production (~603MB, 32 packages) |

---

## SHARED PATTERNS (Framework Foundations for CLIIDE2)

### 1. LLM PROVIDER ABSTRACTION LAYER

All three abstract the LLM behind a unified interface, but with different sophistication levels:

**Grok Build**: Provider implementations for OpenAI, Anthropic, etc. Direct API calls with streaming.

**Hermes Agent**: Gateway module routes to any provider (OpenRouter, Anthropic, custom, local). Features:
- Provider fallback chains with rate-limit detection and cooldown tracking
- Prompt caching awareness (system prompt immutability as invariant)
- Multi-environment: local, Docker, SSH, Modal backends

**OpenCode** (most sophisticated): Route decomposition in `@opencode-ai/llm`:
- **Protocol**: Request/response format (OpenAI chat, Anthropic messages, etc.)
- **Endpoint**: URL resolution
- **Auth**: Credential handling
- **Framing**: SSE/event-stream parsing
- Adding a new OpenAI-compatible provider takes ~10 lines via `Route.make()`
- 15+ providers: OpenAI, Anthropic, Google, Azure, Bedrock, xAI, OpenRouter, etc.

**CONVERGED PATTERN**: A provider registry that normalizes:
- Model selection (provider/model pairs)
- Request/response format (chat completion messages)
- Tool calling (function calling format per provider)
- Streaming responses (SSE/event-stream parsing)
- Fallback chains (primary -> fallback with rate-limit detection)

**For CLIIDE2**: Adopt OpenCode's route decomposition. Protocol/Endpoint/Auth/Framing as orthogonal pieces. This is the cleanest abstraction and makes adding providers trivial.

---

### 2. TOOL SYSTEM

All three implement structured tool calling where the LLM requests actions:

**Grok Build**: MCP-based tool system. Tools defined via MCP protocol, allowing external tool servers. Built-in tools: read_file, write_file, edit, bash, grep, glob, etc. Rust trait-based tool definitions with typed input/output.

**Hermes Agent**: Tool definitions as JSON schemas registered at load time. Tools grouped into named toolsets (web, terminal, file, delegation, etc.). Toolset activation is session-scoped. Each tool has: name, description, parameters schema, handler function. ~20+ built-in tools.

**OpenCode** (most typed): Tool.make() with Effect Schema:
```typescript
Tool.make({
  description: "Write content to one file...",
  input: Schema.Struct({ path: Schema.String, content: Schema.String }),
  output: Schema.Struct({ operation, target, resource, existed }),
  toModelOutput: ({ output }) => [{ type: "text", text: toModelOutput(output) }],
  execute: (input, context) => Effect.gen(function* () { ... })
    .pipe(Effect.mapError(() => new ToolFailure({ message: "..." })))
})
```
- Schema-typed input/output (Effect Schema -> JSON Schema for LLM)
- execute returns `Effect<Output, ToolFailure>` (structured errors)
- toModelOutput converts tool output to LLM-facing content parts
- Permission decoration: `Tool.withPermission(tool, "edit")`

**CONVERGED PATTERN**:
- Tools have: name, description, parameter schema (JSON Schema), typed handler
- LLM receives tool definitions in system prompt or via function calling API
- LLM returns tool_call with name + arguments
- Runtime validates input against schema, executes handler, encodes output
- Result fed back to LLM as tool_result message
- Loop continues until LLM produces final text response
- Permission gating per tool (auto-approve, ask, deny)

**For CLIIDE2**: Implement a typed tool registry. Python: use Pydantic models for input/output schemas. TypeScript: use Zod or Effect Schema. Both map cleanly to JSON Schema for LLM consumption. Key features:
- Decorator/class-based tool registration
- Typed input validation (Pydantic/Zod)
- Async tool handlers
- Permission system (auto-approve, ask, deny per tool)
- Tool grouping (file, terminal, web, etc.)
- MCP compatibility layer for external tools

---

### 3. AGENT LOOP (ReAct Pattern)

All three follow the same core loop with different implementations:

**Grok Build**: Main loop in `main.rs` (3,500 lines). TUI mode processes user input, sends to LLM, handles tool calls via MCP. Headless mode runs via stdio protocol.

**Hermes Agent**: Session loop: user prompt -> add to history -> send to LLM via gateway -> if tool calls, execute and loop -> final text. Max iteration limit. Token budget management. Supports background subagent delegation.

**OpenCode**: Two architectures running in parallel:
- **V1**: SessionPrompt.loop() -> AI SDK streamText() -> event state machine (reasoning, tool-input, tool-call, tool-result, step-finish). Doom loop detection (3 identical calls -> ask user).
- **V2** (cleaner, explicit):
```
while (pending inputs) {
  while (needs continuation) {
    load history from durable store
    resolve model + agent
    materialize tool definitions (permission-filtered)
    build LLM.request({ model, system, messages, tools })
    stream one provider turn
    for each tool-call -> settle via registry, publish result
    await all tool fibers
    if tool calls occurred -> needsContinuation = true
    check for compaction / overflow
  }
  check for new queued inputs
}
```

**CONVERGED PATTERN**:
1. User prompt -> add to conversation history
2. Send history + system prompt + tool definitions to LLM
3. LLM responds with either text or tool call(s)
4. If tool calls: execute tools (parallel if independent), get results
5. Add results to history, go to step 2
6. Loop until max turns, compaction needed, or final text response
7. Context overflow -> auto-compaction (summarize + truncate)

**For CLIIDE2**: Implement an AgentLoop class:
- Configurable max iterations
- Token tracking and early termination
- Real-time token streaming to UI
- Parallel tool execution (independent tool calls run concurrently)
- Doom loop detection (N identical tool calls -> user escalation)
- Auto-compaction on context overflow
- Durable state (persist tool calls before execution)

---

### 4. CONVERSATION / SESSION MANAGEMENT

All three manage conversation state with persistent storage:

**Grok Build**: Session objects with message history. In-memory + local file persistence.

**Hermes Agent**: SQLite message store per session. Full-text search (FTS5) over messages. Session search with context windows. Bookend pattern (first 3 + last 3 messages + match window).

**OpenCode**:
- **V1**: SessionTable + PartTable via Drizzle ORM. Rich parts model (text, tool, reasoning, file, patch, subtask).
- **V2**: Durable inbox (session_input rows promoted at safe boundaries). Context epochs for history replay. Event-driven state (typed EventV2 events).

**CONVERGED PATTERN**:
- Session = unique conversation with ID, title, start time
- Messages = ordered list of {role, content, tool_calls?, tool_results?, reasoning?}
- Persistence to SQLite
- Full-text search over messages
- Context window management (trim old messages when approaching limits)
- Session linking (reference other sessions for context)

**For CLIIDE2**: Implement a SessionStore:
- SQLite-backed message store with Drizzle/SQLAlchemy
- Session CRUD (create, read, search, delete)
- Full-text search (FTS5 in SQLite)
- Context window trimming (keep system + recent messages)
- Session linking (@session references)
- Event-driven updates (publish state changes to UI)

---

### 5. FILE SYSTEM OPERATIONS

All three provide comprehensive file tools:

**Grok Build**: read_file, write_file, search_replace, apply_patch. Optimistic concurrency (writeIfUnchanged). BOM/line-ending preservation. External directory detection. Output bounding (large results stored to disk).

**Hermes Agent**: read_file (paginated), write_file (full overwrite), patch (fuzzy find-and-replace), search_files (ripgrep-backed). Syntax checking after edits. Large file handling with continuation.

**OpenCode**: Read, write, edit (exact string replacement), bash, grep, glob, apply_patch. Location-scoped paths (resolve relative to workspace). Optimistic concurrency via FileMutation. Ripgrep-wrapped search.

**CONVERGED PATTERN**:
- read_file(path, offset, limit) — paginated reading
- write_file(path, content) — full overwrite
- edit/patch(path, old_string, new_string) — targeted find-and-replace
- search_files(pattern, target, path) — content or filename search
- All use ripgrep for fast search
- Fuzzy matching for patches (tolerate whitespace)
- Syntax validation after writes
- Large output bounding (store to disk, return URI)
- Optimistic concurrency (detect file changes between read and write)

**For CLIIDE2**: Implement file tools with:
- Paginated reads (avoid context overflow)
- Fuzzy patch (find-and-replace with tolerance)
- Ripgrep-backed search (content + filename, regex + glob)
- Syntax validation after writes (lint Python, JSON, YAML, TS)
- Optimistic concurrency (StaleContentError on unexpected changes)
- BOM/line-ending preservation

---

### 6. TERMINAL / SHELL INTEGRATION

All three provide shell command execution:

**Grok Build**: Bash tool with timeout, capture limits. External directory detection (parse command tokens). Process-group cleanup.

**Hermes Agent**: terminal tool with foreground/background modes. Background processes have lifecycle (poll, wait, kill, log, submit). PTY support for interactive tools. Environment persistence (venvs, exports persist between calls).

**OpenCode**:
- **V2**: ChildProcess.make() + AppProcess.Service. No PTY, simple stdout/stderr. Timeout: 2min default, 10min max. 1MB capture limit.
- **V1**: Full PTY via node-pty. Persistent shell sessions. Tree-sitter-based bash/PowerShell parsing for approval reduction.

**CONVERGED PATTERN**:
- terminal(command, timeout, workdir, background?) — execute shell command
- Foreground: run and return output
- Background: spawn process, return session ID, manage lifecycle
- Environment persistence (activated venvs, exports persist)
- Working directory per command
- Output capture (stdout, stderr) with size limits
- Exit code tracking

**For CLIIDE2**: Implement a Terminal tool:
- Foreground execution (simple commands, quick return)
- Background processes with lifecycle (poll, wait, kill, log, submit)
- PTY mode for interactive tools (REPLs, pagers)
- Environment state persistence
- Configurable timeouts (default 2min, max 10min)
- Working directory isolation
- Output size limits (1MB in-memory, larger to disk)

---

### 7. CONFIGURATION SYSTEM

All three have layered configuration:

**Grok Build**: Config file with model settings, API keys, tool preferences. Per-project config.

**Hermes Agent**: YAML config (config.yaml) with profile system. Profiles isolate skills, plugins, cron jobs, memories. Hierarchy: defaults -> profile -> user overrides. .env for secrets only. Provider fallback chains.

**OpenCode**: Multi-layer config loading:
```
Global:
  ~/.config/opencode/config.json
  ~/.config/opencode/opencode.json
  ~/.config/opencode/opencode.jsonc
  (legacy config.toml -> auto-migrated)

Per-project:
  <project>/.opencode.json

Environment:
  OPENCODE_CONFIG, OPENCODE_CONFIG_DIR, OPENCODE_CONFIG_CONTENT

Remote (experimental):
  config.url -> fetch JSON from URL, merge into local
```
Config cached with TTL-based invalidation.

**CONVERGED PATTERN**:
- Config file(s) in user home + project root
- Model provider configuration (API keys, endpoints, defaults)
- Tool permission settings (auto-approve, ask, deny)
- Profile/workspace isolation
- Environment variable overrides
- Per-project config overrides global
- Secrets in separate .env file

**For CLIIDE2**: Implement Config:
- Global: ~/.config/cliide2/config.yaml
- Per-project: .cliide2.yaml in project root
- Profile system (isolated toolsets, memories, skills)
- Model provider configuration
- Tool permission presets
- Environment variable overrides
- .env for secrets only

---

### 8. SYSTEM PROMPT / CONTEXT INJECTION

All three inject context via system prompts:

**Grok Build**: System prompt with tool definitions, project context, instructions. Environment context block.

**Hermes Agent**: System prompt assembly from: SOUL.md (agent identity), tool definitions, memory facts, skill instructions, project context (AGENTS.md, CLAUDE.md, .cursorrules), workspace snapshot (git status).

**OpenCode**: Provider-specific prompt templates (prompt/default.txt, prompt/gpt.txt, prompt/anthropic.txt). SystemPrompt.environment() + SystemPrompt.skills() + SystemPrompt.mcp(). Environment context: working directory, workspace root, git status, platform, date, project references.

**CONVERGED PATTERN**:
- Base system prompt (agent identity, core instructions)
- Tool definitions appended
- Project context files (AGENTS.md, etc.)
- Persistent memory facts (injected every turn)
- Skills/procedures (loaded on-demand based on task)
- Workspace snapshot (git status, directory structure)
- Provider-specific prompt variants

**For CLIIDE2**: Implement ContextBuilder:
- Base system prompt (agent identity)
- Tool definition injection (JSON Schema format)
- Memory system (persistent facts across sessions)
- Skills system (procedural memory, loaded on-demand)
- Project context injection (AGENTS.md, etc.)
- Workspace snapshot (git status, directory tree)
- Provider-specific prompt tuning

---

### 9. ERROR HANDLING & RESILIENCE

All three handle errors with structured approaches:

**Grok Build**: Tool errors returned to LLM. Retry with backoff. Doom loop detection.

**Hermes Agent**: Tool errors with descriptive messages. Retry with exponential backoff. Loop detection (same error N times -> escalate to user). Fallback models.

**OpenCode**:
1. Tool-level: ToolFailure typed errors (Effect<Output, ToolFailure>)
2. Schema validation: input decoded via Schema with structured errors
3. LLM errors: LLMError categorized (RateLimit, Authentication, ContextOverflow, ProviderError)
4. Retry policy: configurable with backoff, provider-aware
5. Doom loop detection: 3 identical calls -> user prompt
6. Stream interruption: clean abort of in-flight tool calls
7. Permission rejections: halt or continue based on config

**CONVERGED PATTERN**:
- Structured error types per layer (tool, schema, LLM, permission)
- Tool errors returned as tool_result for LLM retry
- Retry with exponential backoff for transient failures
- Doom loop detection (N identical tool calls -> escalate)
- Graceful degradation (fallback models, alternative tools)
- Clean abort on session cancel

**For CLIIDE2**: Implement error handling:
- Structured error types (ToolError, LLMError, ConfigError, etc.)
- Retry with exponential backoff (transient failures)
- Doom loop detection (3 identical calls -> user escalation)
- Fallback model chains
- Clean abort on session cancellation
- Permission rejection handling

---

### 10. PERMISSION SYSTEM

All three control tool execution permissions:

**Grok Build**: MCP-based permission model. User approval for file writes, bash commands.

**Hermes Agent**: Cron jobs run autonomously. Tool permissions via config. Permission presets for different safety levels.

**OpenCode**: PermissionV2 system:
- Per-tool actions (edit, bash, read, external_directory)
- Wildcard-based rulesets (auto-approve/deny/ask)
- Save-for-later semantics
- Resource-scoped (per file, per path pattern)
- `PermissionV2.Service.assert({ action, resources, sessionID, agent, source })`

**CONVERGED PATTERN**:
- Tools can be: auto-approved, require confirmation, or denied
- Permission presets (dev = allow file+terminal, safe = read-only)
- Dangerous operations (git push, rm -rf, etc.) require explicit confirmation
- Wildcard rules for patterns (auto-approve writes to /src/, deny writes to /config/)
- Permission state persisted per session

**For CLIIDE2**: Implement PermissionSystem:
- Per-tool permission levels (auto, ask, deny)
- Wildcard rules for path patterns
- Permission presets/safe modes
- Confirmation dialog for dangerous operations
- Permission inheritance from config profiles
- Save-for-later (remember choice for session)

---

## UNIQUE PATTERNS WORTH ADOPTING

### From Grok Build (Rust):
- **Actor model**: SessionActor, SamplerActor, LocalTerminalActor — all communicate via channels (mpsc) + spawned tasks. No mutex contention.
- **ACP (Agent Client Protocol)**: Line-buffered JSON-RPC-like protocol for client<->agent communication. Enables TUI, headless, web, IDE extension — all share the same agent runtime.
- **Streaming tool invariants**: `ToolStream` guarantees `[Progress*, Terminal]` shape — structured streaming with defined termination.
- **Persistent shell state**: After each command, shell env (variables, cwd, functions, aliases) is serialized via dump script and replayed before next command via file descriptors (fd 3/4). No PTY needed for state persistence.
- **Two-pass compaction**: Speculative prefix summarization in background, then summarize recent tail at compaction time. Auto-compact at 85% threshold.
- **17 structured error kinds**: ToolErrorKind enum with model-facing messages + developer debugging chains. Categorized as retryable vs terminal.
- **Cgroup-based isolation**: Memory limits, process groups, OOM handling for shell commands.
- **Tool behavior versioning**: Tools support version discriminants (`Current`/`Legacy`) for backward-compatible client contracts.
- **Template-based prompts**: MiniJinja templates with tool-kind resolution (`${{ tools.by_kind.read }}`). Multiple prompt modes (grok_build, codex, opencode).
- **MCP-native**: External tool servers plug in via standard protocol.
- **Optimistic concurrency**: writeIfUnchanged pattern with stale content detection.
- **Headless/stdio mode**: Runs as a service via stdio protocol (like Claude Code).

### From Hermes Agent (Python):
- **AST-based tool discovery**: Tools self-register at import time. AST scanning discovers which modules contain `registry.register()` calls — no centralized manifest. Results memoized on disk (`tool_discovery_cache.json`) keyed by `(mtime_ns, size)` to avoid ~145ms AST parse on every startup.
- **Service-gated tools (check_fn)**: Tools only appear in schema when prerequisites are met (e.g., Home Assistant tools need a token). TTL-cached (30s) with transient-failure suppression (60s grace window) to prevent flaky probes from stripping tools mid-conversation.
- **7 terminal backends**: Local, Docker, SSH, Singularity, Modal, Daytona, Vercel Sandbox. All exposed through unified `execute()` interface. File ops expressed as shell commands for cross-backend consistency.
- **Narrow waist, wide edges**: Core toolset kept minimal. Extension via: skills (markdown) -> plugins (Python+YAML) -> MCP servers -> CLI commands -> new core tool (last resort). This "Footprint Ladder" is explicit doctrine.
- **Session-scoped tool availability**: Tool availability resolves from session identity, not process environment — critical for remote backends.
- **Persistent async event loops**: One per thread, not per-call — prevents "Event loop is closed" errors with cached httpx/AsyncOpenAI clients.
- **Skills system**: Procedural memory as markdown files. Loaded on-demand based on task relevance. Self-improving (patch skills during use).
- **Memory system**: Persistent facts across sessions, injected into every turn. Compact, high-signal entries.
- **Cron jobs**: Scheduled autonomous tasks with delivery to chat platforms.
- **Profile system**: Isolated environments with separate skills, plugins, cron jobs, memories.
- **Delegation**: Spawn subagents for parallel work with isolated contexts.
- **Supply-chain hardened**: Exact-pinned dependencies, lazy-install, venv self-healing. Early recovery at import time.
- **Prompt caching as invariant**: System prompt frozen mid-conversation. Byte-stable for conversation lifetime.
- **Corrupt config recovery**: Backup to timestamped .bak on parse failure, silent fallback to defaults.

### From OpenCode (TypeScript/Bun):
- **Route decomposition**: LLM providers as Protocol + Endpoint + Auth + Framing. Adding a new provider takes ~10 lines via `Route.make()`.
- **Effect-based FP**: Structured concurrency (`FiberSet`), resource management (`acquireRelease`), explicit error types (`Effect<A, E, R>`).
- **Typed schemas end-to-end**: Effect Schema -> JSON Schema -> LLM -> validation -> execution. No runtime coercion.
- **V2 durable design**: Durable inbox (session_input rows promoted at safe boundaries). Explicit continuation. Context epochs for history replay. Tool calls recorded before side effects begin.
- **Event-driven state**: Typed EventV2 events for all state changes. UI subscribes to events.
- **Doom loop detection**: 3 consecutive identical tool calls -> user prompt. Configurable.
- **Location-scoped services**: Multi-workspace support via path resolution + permission scoping.
- **Managed output storage**: Large tool outputs stored to disk, returned as URIs.
- **Monorepo architecture**: Clean package separation (32 packages: llm, core, opencode, tui, server, protocol, etc.).
- **Schema -> JSON Schema bridge**: Effect Schema types define both runtime validation AND LLM tool definitions.

---

## CLIIDE2 FRAMEWORK ARCHITECTURE

### Core Modules (mapped to shared patterns):

```
cliide2/
  provider/        # LLM provider abstraction (route decomposition a la OpenCode)
    registry.py    # ProviderRegistry (pluggable providers)
    route.py       # Protocol + Endpoint + Auth + Framing
    stream.py      # Token streaming with real-time rendering
    fallback.py    # Model fallback chains with rate-limit detection

  tool/            # Tool system (typed schemas a la OpenCode)
    registry.py    # ToolRegistry (decorator-based registration)
    schema.py      # Input/output validation (Pydantic -> JSON Schema)
    handler.py     # Async tool handlers
    permission.py  # Permission gating per tool
    mcp.py         # MCP compatibility layer

  agent/           # Agent loop (ReAct pattern)
    loop.py        # AgentLoop (prompt -> LLM -> tool -> repeat)
    compaction.py  # Context overflow handling (summarize + truncate)
    loop_detect.py # Doom loop detection
    delegation.py  # Subagent spawning (a la Hermes)

  session/         # Conversation management (SQLite + FTS)
    store.py       # SessionStore (SQLite-backed)
    message.py     # Message model (role, content, tool_calls, results)
    search.py      # Full-text search (FTS5)
    context.py     # Context window management

  context/         # Context injection (system prompt assembly)
    builder.py     # ContextBuilder (assemble system prompt)
    memory.py      # Persistent facts across sessions
    skills.py      # Procedural memory (markdown files, on-demand load)
    project.py     # Project context injection (AGENTS.md, etc.)
    workspace.py   # Workspace snapshot (git status, tree)

  config/          # Configuration (layered YAML + env)
    loader.py      # Config loader (global + project + env overrides)
    profile.py     # Profile system (isolated environments)
    preset.py      # Permission presets

  file/            # File operations (ripgrep-backed)
    read.py        # Paginated reads
    write.py       # Full overwrite + syntax validation
    patch.py       # Fuzzy find-and-replace
    search.py      # Ripgrep content/filename search
    concurrency.py # Optimistic concurrency (StaleContentError)

  terminal/        # Shell integration
    foreground.py  # Simple command execution
    background.py  # Process lifecycle (poll, wait, kill, log)
    pty.py         # PTY mode for interactive tools
    env.py         # Environment state persistence

  error/           # Error handling
    types.py       # Structured error types
    retry.py       # Retry with exponential backoff
    escalation.py  # User escalation for persistent failures

  permission/      # Permission system
    rules.py       # Wildcard-based rules
    dialog.py      # Confirmation dialogs
    preset.py      # Safe mode presets

  cron/            # Scheduled tasks (from Hermes)
    scheduler.py   # Cron job management
    delivery.py    # Output delivery to channels

  tui/             # Terminal UI
    app.py         # TUI application
    components.py  # UI components
    events.py      # Event-driven updates
```

### Recommended Tech Stack:

| Layer | Choice | Rationale |
|-------|--------|-----------|
| Language | Python 3.11+ | Faster iteration, rich ecosystem (Pydantic, SQLite, ripgrep) |
| OR | TypeScript | Type safety, Bun performance, OpenCode patterns |
| Storage | SQLite | All three use it. FTS5 for search. Drizzle/SQLAlchemy for ORM. |
| Search | ripgrep (rg) | All three use it. Fast, reliable, supports regex + glob. |
| CLI Framework | Textual (Python) or Ink (TS) | Rich TUI with real-time updates |
| Config | YAML + env vars | Human-readable, environment override support |
| LLM Protocol | OpenAI-compatible API | Universal standard + provider adapters |
| Validation | Pydantic (Python) or Zod (TS) | JSON Schema export, typed validation |
| Concurrency | asyncio (Python) or Effect (TS) | Async tool execution, streaming |

### Language Decision Matrix:

| Factor | Python | TypeScript |
|--------|--------|------------|
| Ecosystem | Rich (ripgrep, SQLite, async) | Growing (Bun ecosystem) |
| Type safety | Pydantic at runtime | Compile-time + runtime |
| Performance | Good with asyncio | Better with Bun |
| Learning curve | Low | Medium |
| Community | Large | Large |
| Effect/structured concurrency | No direct equivalent | Effect provides this |
| Recommendation | If prioritizing dev speed | If prioritizing type safety |

### Key Design Decisions for CLIIDE2:

1. **Start with Python** for rapid iteration. Rich ecosystem, Pydantic for schemas, asyncio for concurrency.
2. **Adopt OpenCode's route decomposition** for providers. Protocol/Endpoint/Auth/Framing. Adding a provider takes ~10 lines.
3. **Adopt Hermes' skills + memory** for persistent knowledge. Self-improving markdown-based procedural memory.
4. **Typed tool system** (Pydantic -> JSON Schema). End-to-end type safety from schema to LLM to execution.
5. **AST-based tool discovery** (from Hermes). Tools self-register at import time. Cache discovery results on disk keyed by mtime.
6. **Durable inbox pattern** (from OpenCode V2). Record tool calls before side effects. Explicit continuation.
7. **MCP compatibility** (from Grok Build). Standard protocol for external tool servers.
8. **SQLite + FTS5** for session storage. Proven across all three projects.
9. **Ripgrep** for file search. Proven across all three projects.
10. **Event-driven UI updates**. Decouple agent loop from UI rendering (like OpenCode's EventV2).
11. **Permission system from day one**. Wildcard rules, presets, confirmation dialogs (from OpenCode).
12. **Two-pass compaction** (from Grok Build). Background prefix summarization + tail summarization at compaction time.
13. **Persistent shell state** (from Grok Build). Serialize env after each command, replay before next. No PTY needed for state.
14. **Service-gated tools** (from Hermes). Tools only appear when prerequisites met, TTL-cached with transient-failure suppression.
15. **Narrow waist, wide edges** (from Hermes). Core toolset minimal. Extension via skills -> plugins -> MCP -> CLI -> core tool.

---

## CONCLUSION

The three projects converge on 10 core patterns that form a solid foundation for CLIIDE2:

1. Provider abstraction (route decomposition wins)
2. Typed tool registry (Pydantic/Zod -> JSON Schema)
3. ReAct agent loop (with compaction + loop detection)
4. SQLite session store (with FTS5 search)
5. File ops (paginated read, fuzzy patch, ripgrep search)
6. Terminal (foreground + background + PTY)
7. Layered config (global + project + env)
8. Context builder (memory + skills + project files)
9. Error resilience (structured errors, retry, escalation)
10. Permission system (wildcard rules, presets)

Best unique features to adopt:
- From Grok Build: MCP compatibility, optimistic concurrency, headless mode
- From Hermes: Skills, memory, cron jobs, delegation, profile system
- From OpenCode: Route decomposition, typed schemas, durable inbox, event-driven state

CLIIDE2's differentiation: Combine the best of all three into a local-first, LLM-driven CLI IDE that is fast (ripgrep + SQLite), safe (permission system), extensible (MCP + skills), and persistent (memory + sessions).
