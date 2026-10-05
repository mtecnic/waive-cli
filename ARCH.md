> **FROZEN — historical design document (2026-08).** This is the spec ramp was built
> against, preserved as written: paths say `cliide2` (ramp's working name at the time),
> pins are of their time, and some decisions were deliberately improved on during the
> build. **What is actually built,
> where it deviates and why, lives in [`docs/CURRENT.md`](docs/CURRENT.md).** Amend
> that file, not this one.

# CLIIDE2 Architecture

Local-first, LLM-driven CLI IDE and coding agent.
Built on OpenAI-compatible API standard. Auto-discovers local endpoints.

---

## Design Principles

1. **Local LLM first** — Ollama, llama.cpp, vLLM, LM Studio. All speak OpenAI `/v1/chat/completions`.
2. **Auto-discovery** — give it an IP/port, it finds the server, lists models, caches results.
3. **Narrow waist, wide edges** (Hermes) — small core, extension via skills -> plugins -> MCP -> CLI.
4. **Narrow waist, wide edges** (Hermes) — tools self-register, AST discovery, cached on disk.
5. **Durable before action** (OpenCode V2) — tool calls recorded before side effects.
6. **Event-driven UI** (OpenCode EventV2) — agent loop decoupled from rendering.
7. **Actor-isolated sessions** (Grok Build) — each session is an async actor with channel-based comms.
8. **Prompt cache as invariant** (Hermes) — system prompt frozen mid-conversation, byte-stable.
9. **Supply-chain hardened** (Hermes) — exact-pinned deps, self-healing venv, lazy-install.
10. **Permission from day one** (OpenCode) — wildcard rules, presets, confirmation dialogs.

---

## Runtime Model

```
┌─────────────────────────────────────────────────────┐
│                      User (TUI)                     │
│  Textual-based terminal UI, event-driven rendering   │
└──────────────────┬──────────────────────────────────┘
                   │ Event bus (asyncio.Queue)
┌──────────────────▼──────────────────────────────────┐
│               Session Actor (per session)            │
│  - Owns conversation history                         │
│  - Routes SessionCommand via asyncio channels        │
│  - Manages sampling, tool execution, compaction      │
│  - Publishes typed events to UI                      │
└──┬──────────────┬──────────────┬────────────────────┘
   │              │              │
   ▼              ▼              ▼
┌──────┐   ┌──────────┐   ┌──────────┐
│ LLM  │   │  Tools   │   │ Session  │
│Actor │   │ Registry │   │  Store   │
└──┬───┘   └────┬─────┘   └────┬─────┘
   │            │              │
   ▼            ▼              ▼
┌─────────────────────────────────────────────────────┐
│              Shared Services Layer                   │
│  ProviderDiscovery | FileSystem | Terminal           │
│  PermissionManager | ConfigManager | MemoryStore     │
│  SkillManager      | SkillLoader   | CronScheduler   │
└─────────────────────────────────────────────────────┘
```

---

## Module Architecture

### 1. PROVIDER + AUTO-DISCOVERY (`cliide2/provider/`)

Auto-discovers local LLM endpoints. No manual model registration needed — give it an address, it finds everything.

**Discovery protocol (auto-discovery):**

```
User provides:  127.0.0.1:11434  (or any IP:port)

Discovery steps:
  1. Health check: GET /  (or /health)
  2. OpenAI std:   GET /v1/models  → list available models
  3. Ollama legacy: GET /api/tags  → fallback model listing
  4. Parse response → extract model names, sizes, IDs
  5. Cache result (disk, keyed by endpoint + mtime)
  6. TTL refresh (5 min default, configurable)
  7. On failure → mark endpoint down, try next in chain

Supports multiple endpoints simultaneously:
  Primary:  127.0.0.1:11434 (Ollama)
  Fallback: 127.0.0.1:8080  (llama.cpp server)
  Fallback: 0.0.0.0:8000    (vLLM)

Auto-discovery also scans common ports on localhost:
  11434 (Ollama), 8080 (llama.cpp), 8000 (vLLM), 5173 (LM Studio)
```

**Route decomposition** (from OpenCode, adapted for OpenAI-only):
- Since all local LLMs speak OpenAI-compatible API, the decomposition is simpler:
  - **Endpoint**: URL resolution (`http://127.0.0.1:11434/v1/...`)
  - **Auth**: Optional API key (some local servers require it)
  - **Protocol**: OpenAI chat completions (fixed)
  - **Framing**: SSE streaming parsing (fixed)
- Adding a new provider = configure an endpoint + optional auth key.

**Module files:**
```
provider/
  registry.py       # ProviderRegistry — manages active endpoints
  discovery.py      # AutoDiscovery — probe IP, list models, cache results
  endpoint.py       # Endpoint — URL, auth, timeout, SSE parsing
  stream.py         # Token streaming with real-time rendering
  fallback.py       # FallbackChain — primary -> fallback with rate-limit detection
  cache.py          # Discovery cache (disk, keyed by endpoint + mtime)
```

**Key interfaces:**

```python
class Endpoint(ABC):
    url: str              # http://127.0.0.1:11434
    base_path: str        # /v1 (OpenAI standard)
    api_key: str | None   # optional
    timeout: int          # request timeout
    streaming: bool       # SSE support

    @abstractmethod
    async def chat(messages, tools=None, stream=True) -> AsyncGenerator[Chunk]

class AutoDiscovery:
    """Probes an IP/port and discovers available models."""

    async def discover(self, address: str) -> DiscoveryResult:
        """Probe address, return endpoint info + model list."""
        # Steps: health check, /v1/models, /api/tags fallback
        # Cache result on disk with TTL

    async def scan_local(self) -> list[DiscoveryResult]:
        """Scan common ports on localhost (11434, 8080, 8000, 5173)."""

    async def refresh(self, address: str) -> DiscoveryResult:
        """Force refresh discovery for an address."""

class DiscoveryResult:
    endpoint: Endpoint
    models: list[ModelInfo]
    last_seen: datetime
    healthy: bool

class ModelInfo:
    name: str         # e.g. "llama3.1:8b"
    size: int         # bytes
    digest: str       # model hash
    modified: datetime

class ProviderRegistry:
    """Manages active endpoints with fallback chains."""

    def add(self, endpoint: Endpoint) -> None
    def remove(self, address: str) -> None
    def get_chain(self) -> list[Endpoint]
    async def chat(self, messages, tools=None) -> AsyncGenerator[Chunk]
        # Tries primary, falls back on error
        # Rate-limit detection + cooldown tracking (Hermes pattern)
```

**Auto-discovery trigger:**
- On config load: discover all configured endpoints
- On demand: `cliide2 discover 127.0.0.1:11434`
- Periodic: TTL-based refresh (5 min default)
- On failure: retry discovery after cooldown
- Port scan: `cliide2 scan` probes common ports on localhost

---

### 2. TOOL SYSTEM (`cliide2/tool/`)

Typed tool registry with AST-based self-discovery, service gating, and MCP compatibility.

**AST-based tool discovery** (from Hermes):
- Each tool file calls `registry.register()` at module-level import time.
- On startup, AST scan finds which `.py` files contain `registry.register()`.
- Only discovered modules are imported (avoids circular deps).
- Discovery results memoized on disk (`~/.cliide2/cache/tool_discovery.json`) keyed by `(mtime_ns, size)`.
- Skips AST parse on subsequent runs if files unchanged (~145ms saved).

**Service-gated tools** (from Hermes):
- Tools declare a `check_fn` (availability probe).
- Tool only appears in schema when `check_fn` passes.
- `check_fn` results TTL-cached (30s default).
- Transient-failure suppression (60s grace window) prevents flaky probes from stripping tools mid-conversation.

**Module files:**
```
tool/
  registry.py       # ToolRegistry + AST discovery + disk cache
  schema.py         # Pydantic models -> JSON Schema for LLM
  base.py           # Tool base class (name, description, input, output, execute)
  permission.py     # Permission gating per tool
  mcp.py            # MCP server client (external tool protocol)
  packs.py          # Tool packs (register sets of tools at once)

  # Built-in tools (each in its own file, self-registering):
  builtin/
    read_file.py    # Paginated reads, image/base64 support
    write_file.py   # Full overwrite + syntax validation
    patch.py        # Fuzzy find-and-replace (9 strategies)
    search_files.py # Ripgrep-backed content/filename search
    terminal.py     # Shell execution (foreground + background)
    process.py      # Background process lifecycle (poll, wait, kill, log)
    session_search.py  # Cross-session FTS5 search
    skill_view.py   # Load skill markdown
    memory.py       # Read/write persistent memory
    todo.py         # Task list management
```

**Key interfaces:**

```python
from pydantic import BaseModel
from abc import ABC, abstractmethod

class ToolBase(ABC):
    name: str
    description: str
    toolset: str          # "file", "terminal", "web", "memory", etc.
    permission_action: str | None  # "edit", "bash", "read", None
    check_fn: Callable[[], bool] | None  # service gate
    max_result_chars: int = 8192

    @abstractmethod
    async def execute(self, args: dict, context: ToolContext) -> ToolResult:
        ...

class ToolInput(BaseModel):
    """Typed input schema — exported to JSON Schema for LLM."""
    ...

class ToolOutput(BaseModel):
    """Typed output schema — validated before returning to LLM."""
    ...

class ToolResult:
    content: str              # text returned to LLM
    paths: list[str]          # file paths if output stored to disk
    error: ToolError | None
    progress: bool = False    # streaming progress update

class ToolContext:
    session_id: str
    workdir: str
    permission: PermissionManager
    notification: NotificationHandle
    env: dict                 # shell environment snapshot

class ToolRegistry:
    """AST-based self-discovery with disk cache."""

    _tools: dict[str, ToolBase]
    _discovery_cache: Path    # ~/.cliide2/cache/tool_discovery.json

    def register(self, tool: ToolBase) -> None
    def unregister(self, name: str) -> None
    def discover_builtins(self, path: str) -> list[ToolBase]
        # AST scan: find files with registry.register() calls
        # Cache keyed by (mtime_ns, size) — skip if unchanged
    def get_available(self, context: ToolContext) -> list[ToolBase]
        # Filter by check_fn (service gate) + permissions
    def get_schemas(self, context: ToolContext) -> list[dict]
        # Return JSON Schema array for LLM function calling
    async def execute(self, name: str, args: dict, context: ToolContext) -> ToolResult
```

**Tool registration example:**

```python
# tool/builtin/read_file.py

from pydantic import BaseModel, Field
from cliide2.tool.base import ToolBase, ToolResult, ToolContext

class ReadFileInput(BaseModel):
    path: str = Field(description="File path (absolute or relative)")
    offset: int = Field(default=1, description="Start line (1-indexed)")
    limit: int = Field(default=500, description="Max lines to return")

class ReadFileTool(ToolBase):
    name = "read_file"
    description = "Read a text file with pagination"
    toolset = "file"
    permission_action = None  # read-only, always allowed
    check_fn = None           # always available (no external dependency)

    async def execute(self, args: dict, context: ToolContext) -> ToolResult:
        input = ReadFileInput(**args)
        content = await read_file(input.path, input.offset, input.limit, context.workdir)
        return ToolResult(content=content)

# Self-register at import time
ToolRegistry.instance().register(ReadFileTool())
```

**MCP compatibility** (from Grok Build):
- MCP server client connects to external tool servers via stdio or HTTP.
- Tools discovered from MCP servers are added to the registry with `mcp_` prefix.
- MCP tool calls routed through `mcp.py` client.
- Supports stdio transport (spawned process) and HTTP/SSE transport.

```python
# tool/mcp.py

class MCPServer:
    name: str
    transport: Transport  # stdio or HTTP/SSE

    async def connect(self) -> None
    async def list_tools(self) -> list[MCPTool]
    async def call_tool(self, name: str, args: dict) -> MCPResult
    async def disconnect(self) -> None

class MCPTool(ToolBase):
    """Wraps an MCP server tool in the standard tool interface."""
```

---

### 3. AGENT LOOP (`cliide2/agent/`)

Durable inbox, explicit continuation, doom loop detection, two-pass compaction.

**Actor model** (from Grok Build):
- Each session is a `SessionActor` — an asyncio task with its own channel.
- Commands sent via `asyncio.Queue` (prompt, cancel, shutdown, resume).
- No mutex contention — each actor owns its state.

**Durable inbox** (from OpenCode V2):
- Tool calls recorded to SQLite before side effects begin.
- On crash/restart, unexecuted tool calls are replayed.
- Explicit continuation loop (not streaming-dependent).

**Module files:**
```
agent/
  loop.py           # AgentLoop — main ReAct loop
  session_actor.py  # SessionActor — per-session async actor
  compaction.py     # Two-pass compaction (prefix + tail summarization)
  doom_loop.py      # Doom loop detection (N identical calls -> escalation)
  durable_inbox.py  # Persist tool calls before execution
  delegation.py     # Subagent spawning (parallel work)
  sampler.py        # LLM sampling with retry + cancellation
```

**Agent loop flow:**

```python
class AgentLoop:
    """Main ReAct loop with durable state."""

    max_iterations: int = 50
    doom_threshold: int = 3  # identical tool calls before escalation

    async def run(self, session: SessionActor, user_prompt: str):
        # 1. Admit prompt to durable inbox
        input_id = await durable_inbox.admit(session.id, user_prompt)

        # 2. Main loop: while pending inputs
        while durable_inbox.has_pending(session.id):
            # 2a. Load history from durable store
            history = await session.load_history()

            # 2b. Resolve model + fallback chain
            model = await config.get_model()

            # 2c. Materialize tool definitions (permission-filtered)
            tools = registry.get_schemas(session.context)

            # 2d. Build request
            request = LLMRequest(
                model=model,
                system=await context_builder.build(session),
                messages=history.to_openai_format(),
                tools=tools,
            )

            # 2e. Stream one provider turn
            async for event in provider.stream(request):
                if event.type == "token":
                    await session.publish(SessionEvent.Token(event.text))
                elif event.type == "tool_call":
                    # 2f. Record tool call in durable inbox BEFORE execution
                    call_id = await durable_inbox.record_call(
                        session.id, event.tool_name, event.tool_args
                    )

                    # 2f. Check doom loop
                    if doom_loop.is_doom(session.id, event.tool_name, event.tool_args):
                        await session.publish(SessionEvent.DoomLoop(event.tool_name))
                        # Ask user for permission to proceed
                        break

                    # 2g. Execute tool
                    result = await registry.execute(
                        event.tool_name, event.tool_args, session.context
                    )

                    # 2h. Record result in durable inbox
                    await durable_inbox.record_result(call_id, result)

                    # 2i. Publish result event
                    await session.publish(SessionEvent.ToolResult(result))

            # 2j. Check for compaction
            if compaction.needs_compaction(session):
                await compaction.compact(session, two_pass=True)

            # 2k. Promote durable inbox entries to visible messages
            await durable_inbox.promote(session.id)
```

**Two-pass compaction** (from Grok Build):
- Pass 1: Background summarization of conversation prefix (runs during normal turns).
- Pass 2: At compaction time, summarize recent tail + merge with prefix summary.
- Auto-trigger at 85% context window threshold.
- Configurable compact model (smaller/faster model for summarization).

```python
class CompactionEngine:
    """Two-pass compaction with background prefix summarization."""

    threshold: float = 0.85  # compact at 85% of context window

    async def background_summarize(self, session: SessionActor):
        # Runs in background during normal turns
        # Summarizes oldest N messages into a compact prefix

    async def compact(self, session: SessionActor, two_pass: bool = True):
        # Pass 1: Use cached background summary (if available)
        # Pass 2: Summarize recent messages
        # Merge: prefix_summary + recent_summary -> new system reminder
        # Replace: truncate old messages, keep tail + summaries
```

**Doom loop detection** (from OpenCode):
- Track last N tool calls per session.
- If N consecutive calls have identical (tool_name, tool_args) -> escalation.
- Escalation: ask user if should retry, change approach, or stop.
- Configurable threshold (default 3).

```python
class DoomLoopDetector:
    """Detect repeated identical tool calls."""

    window_size: int = 5
    threshold: int = 3

    def is_doom(self, session_id: str, tool_name: str, args: dict) -> bool:
        recent = self.get_recent(session_id, self.window_size)
        identical = [c for c in recent if c.name == tool_name and c.args == args]
        return len(identical) >= self.threshold
```

**Subagent delegation** (from Hermes):
- Spawn isolated subagent sessions for parallel work.
- Each subagent gets its own conversation, tools, working directory.
- Live transcripts streamed to parent for monitoring.
- Max depth = 1 (no nested delegation).

```python
class Delegator:
    """Spawn subagents for parallel work."""

    max_concurrent: int = 3

    async def delegate(self, goal: str, context: str) -> DelegationResult:
        # Spawn new SessionActor with isolated context
        # Stream live transcript to parent
        # Return consolidated result

    async def delegate_batch(self, tasks: list[DelegationTask]) -> list[DelegationResult]:
        # Parallel delegation (up to max_concurrent)
```

---

### 4. SESSION + CONVERSATION (`cliide2/session/`)

SQLite-backed with FTS5, event-driven, rich message model.

**Module files:**
```
session/
  store.py          # SessionStore — SQLite CRUD + FTS5
  message.py        # Message model (role, content, tool_calls, results)
  search.py         # Full-text search (FTS5)
  context.py        # Context window management (trimming, epoch tracking)
  events.py         # Typed event definitions (SessionEvent.* variants)
  actor.py          # SessionActor — per-session async task + channel
```

**SQLite schema:**

```sql
-- Sessions
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    title TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP,
    model TEXT,
    workdir TEXT,
    profile TEXT
);

-- Messages (with FTS5 virtual table)
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('system', 'user', 'assistant', 'tool')),
    content TEXT,
    tool_calls TEXT,        -- JSON array of tool calls
    tool_results TEXT,      -- JSON array of results
    model TEXT,
    tokens INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);

-- FTS5 for full-text search
CREATE VIRTUAL TABLE messages_fts USING fts5(
    content, content=['messages'], content_rowid='rowid'
);

-- Durable inbox (tool calls recorded before execution)
CREATE TABLE durable_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    input_type TEXT NOT NULL,  -- 'prompt', 'tool_call', 'tool_result'
    payload TEXT NOT NULL,     -- JSON serialized payload
    status TEXT DEFAULT 'pending',  -- 'pending', 'executing', 'completed'
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    promoted_at TIMESTAMP,     -- NULL until promoted to visible message
    FOREIGN KEY (session_id) REFERENCES sessions(id)
);
```

**Key interfaces:**

```python
class Message:
    id: int
    session_id: str
    role: str  # 'system', 'user', 'assistant', 'tool'
    content: str
    tool_calls: list[ToolCall] | None
    tool_results: list[ToolResult] | None
    model: str | None
    tokens: int | None
    created_at: datetime

class ToolCall:
    id: str
    name: str
    args: dict

class SessionStore:
    """SQLite-backed session CRUD with FTS5 search."""

    async def create_session(self, workdir: str, profile: str) -> str
    async def get_session(self, id: str) -> Session
    async def list_sessions(self, limit: int = 20) -> list[Session]
    async def add_message(self, message: Message) -> int
    async def get_messages(self, session_id: str, offset: int, limit: int) -> list[Message]
    async def search(self, query: str, limit: int = 10) -> list[SearchHit]
    async def delete_session(self, session_id: str) -> None

class SessionActor:
    """Per-session async actor with channel-based comms."""

    id: str
    _command_queue: asyncio.Queue  # SessionCommand variants
    _event_queue: asyncio.Queue   # SessionEvent variants (to UI)

    async def run(self):
        """Main actor loop: process commands, publish events."""
        while True:
            command = await self._command_queue.get()
            match command:
                case PromptCommand(text):
                    result = await self.agent_loop.run(self, text)
                    await self.publish(SessionEvent.TurnComplete(result))
                case CancelCommand():
                    await self.cancel_current_turn()
                case ShutdownCommand():
                    await self.flush()
                    break

    async def send(self, command: SessionCommand) -> None
    async def publish(self, event: SessionEvent) -> None
    async def load_history(self) -> list[Message]
```

**Event types** (from OpenCode EventV2, adapted):

```python
@dataclass
class SessionEvent:
    pass

@dataclass
class TokenEvent(SessionEvent):
    text: str

@dataclass
class ToolCallEvent(SessionEvent):
    tool_name: str
    args: dict
    call_id: str

@dataclass
class ToolResultEvent(SessionEvent):
    call_id: str
    result: ToolResult

@dataclass
class TurnStartEvent(SessionEvent):
    iteration: int

@dataclass
class TurnCompleteEvent(SessionEvent):
    final_text: str
    tokens_used: int
    duration_ms: int

@dataclass
class CompactionEvent(SessionEvent):
    messages_before: int
    messages_after: int

@dataclass
class DoomLoopEvent(SessionEvent):
    tool_name: str
    repeat_count: int

@dataclass
class ErrorEvent(SessionEvent):
    error: ToolError | LLMError
```

---

### 5. CONTEXT BUILDER (`cliide2/context/`)

System prompt assembly from memory, skills, project files, workspace state.

**Module files:**
```
context/
  builder.py        # ContextBuilder — assemble system prompt
  memory.py         # MemoryStore — persistent facts (key-value, compact)
  skills.py         # SkillManager — on-demand skill loading
  project.py        # ProjectContext — AGENTS.md, CLAUDE.md, etc.
  workspace.py      # WorkspaceSnapshot — git status, directory tree
  prompt.py         # Prompt templates (base, tool definitions, mode variants)
```

**Memory system** (from Hermes):
- Persistent facts stored as key-value pairs in SQLite.
- Compact, high-signal entries only (no task progress, no temp state).
- Injected into every turn as system prompt section.
- Character limit enforced (budget-based).

```python
class MemoryStore:
    """Persistent facts across sessions."""

    target: str  # 'user' or 'memory'

    async def add(self, target: str, content: str) -> None
    async def replace(self, target: str, old_text: str, new_text: str) -> None
    async def remove(self, target: str, old_text: str) -> None
    async def get_all(self, target: str) -> str  # Returns formatted text for prompt
    async def char_count(self) -> int
```

**Skills system** (from Hermes):
- Skills are markdown files in `~/.cliide2/skills/` or `./skills/` (project-local).
- Each skill has YAML frontmatter (name, description, triggers) + markdown body.
- Loaded on-demand based on task relevance (keyword matching on skill descriptions).
- Self-improving: skills can be patched during use.

```python
class Skill:
    name: str
    description: str
    triggers: list[str]    # keywords that trigger loading
    category: str | None
    content: str            # markdown body

class SkillManager:
    """On-demand skill loading with relevance matching."""

    async def load_skills(self, query: str) -> list[Skill]:
        # Match query keywords against skill triggers/descriptions
        # Return relevant skills

    async def format_for_prompt(self, skills: list[Skill]) -> str:
        # Format skills as XML blocks for system prompt injection
```

**Context builder flow:**

```python
class ContextBuilder:
    """Assemble system prompt from multiple sources."""

    async def build(self, session: SessionActor) -> str:
        parts = []

        # 1. Base system prompt (agent identity)
        parts.append(await self.base_prompt())

        # 2. Memory facts (persistent, injected every turn)
        memory = await memory_store.get_all('user') + await memory_store.get_all('memory')
        if memory:
            parts.append(f"<memory>\n{memory}\n</memory>")

        # 3. Project context (AGENTS.md, CLAUDE.md, .cursorrules)
        project = await self.load_project_context(session.workdir)
        if project:
            parts.append(f"<project-context>\n{project}\n</project-context>")

        # 4. Skills (loaded on-demand based on current task)
        skills = await skill_manager.load_skills(session.current_query)
        if skills:
            parts.append(skill_manager.format_for_prompt(skills))

        # 5. Workspace snapshot (git status, directory tree)
        workspace = await workspace_snapshot(session.workdir)
        parts.append(f"<workspace>\n{workspace}\n</workspace>")

        # 6. Tool definitions (JSON Schema for function calling)
        # (Sent separately via API tools parameter, not in system prompt)

        # 7. System prompt is frozen for conversation lifetime
        #    (prompt cache invariant from Hermes)
        return "\n\n".join(parts)
```

---

### 6. FILE OPERATIONS (`cliide2/file/`)

Paginated reads, fuzzy patch, ripgrep, optimistic concurrency.

**Module files:**
```
file/
  read.py           # Paginated reads (text, binary detection, notebooks)
  write.py          # Full overwrite + syntax validation
  patch.py          # Fuzzy find-and-replace (9 strategies)
  search.py         # Ripgrep-backed search (content + filename)
  concurrency.py    # Optimistic concurrency (StaleContentError)
  util.py           # Path resolution, BOM/line-ending preservation
```

**Fuzzy patch** (from Hermes, 9 strategies):
1. Exact match
2. Normalize whitespace
3. Normalize indentation (tabs vs spaces)
4. Ignore trailing whitespace
5. Ignore leading whitespace
6. Normalize line endings (CRLF vs LF)
7. Collapse multiple blank lines
8. Ignore comment-only lines
9. Fuzzy substring match (Levenshtein distance threshold)

```python
class FileReader:
    @staticmethod
    async def read(path: str, offset: int = 1, limit: int = 500, workdir: str = ".") -> ReadResult:
        # Paginated read with line numbers
        # Auto-extract Jupyter notebooks, Word docs, Excel
        # Large file truncation with continuation hint

class FileWriter:
    @staticmethod
    async def write(path: str, content: str, workdir: str = ".") -> WriteResult:
        # Full overwrite, auto-create parent dirs
        # Syntax validation (.py, .json, .yaml, .toml, .ts, .js)
        # BOM/line-ending preservation

class FilePatcher:
    @staticmethod
    async def patch(path: str, old_string: str, new_string: str,
                     replace_all: bool = False, workdir: str = ".") -> PatchResult:
        # 9 fuzzy-matching strategies
        # Returns unified diff
        # Syntax validation after patch
        # Optimistic concurrency (check file unchanged since last read)

class FileSearcher:
    @staticmethod
    async def search(pattern: str, target: str, path: str = ".",
                     file_glob: str = None, limit: int = 50,
                     output_mode: str = "content", context: int = 0) -> SearchResult:
        # Ripgrep-backed (rg)
        # target: "content" (regex in files) or "files" (glob by name)
        # output_mode: "content", "files_only", "count"
```

**Optimistic concurrency** (from Grok Build):

```python
class OptimisticLock:
    """Detect file changes between read and write."""

    _file_snapshots: dict[str, dict]  # path -> {mtime, size, hash}

    @staticmethod
    async def capture(path: str) -> dict:
        mtime = os.path.getmtime(path)
        size = os.path.getsize(path)
        content_hash = hashlib.sha256(open(path, 'rb').read()).hexdigest()
        return {"mtime": mtime, "size": size, "hash": content_hash}

    @staticmethod
    async def check(path: str, snapshot: dict) -> bool:
        current = await OptimisticLock.capture(path)
        return current["hash"] == snapshot["hash"]

class StaleContentError(Exception):
    """Raised when file changed between read and write."""
```

---

### 7. TERMINAL / SHELL (`cliide2/terminal/`)

Foreground + background execution, persistent shell state, PTY mode.

**Persistent shell state** (from Grok Build):
- After each command, serialize shell env (variables, cwd, functions, aliases, options).
- Before next command, replay serialized env via fd 3/4.
- No PTY needed for state persistence — simple and portable.

**Module files:**
```
terminal/
  foreground.py     # Simple command execution (run and return)
  background.py     # Background process lifecycle
  pty.py            # PTY mode for interactive tools
  env.py            # Environment state persistence (dump/replay)
  process.py        # Process management (poll, wait, kill, log, submit)
```

**Persistent shell state:**

```python
class ShellEnv:
    """Serialize and replay shell environment."""

    @staticmethod
    async def dump(fd: int = 3) -> str:
        """Dump current shell env to file descriptor."""
        # Export all variables, cwd, functions, aliases, options
        # Via embedded shell script

    @staticmethod
    async def replay(env_dump: str, fd: int = 4) -> None:
        """Replay shell env from dump into new shell."""
        # Source the dump into new shell session

class ForegroundTerminal:
    """Simple command execution — run and return output."""

    @staticmethod
    async def run(command: str, timeout: int = 120,
                   workdir: str = ".", env: ShellEnv = None) -> TerminalResult:
        # Execute command with shell env replay
        # Capture stdout/stderr with size limit (1MB in-memory)
        # Return output, exit code, duration

class BackgroundProcess:
    """Long-running process with lifecycle management."""

    session_id: str
    pid: int
    stdout_path: Path      # Output file (for processes > 1MB)
    started_at: datetime
    timeout: int | None

    @classmethod
    async def spawn(cls, command: str, ...) -> "BackgroundProcess"
    async def poll(self) -> ProcessStatus
    async def log(self, offset: int = -200, limit: int = 200) -> str
    async def wait(self, timeout: int = 60) -> ProcessExit
    async def kill(self) -> None
    async def write(self, data: str) -> None     # Send raw data (no newline)
    async def submit(self, data: str) -> None    # Send data + Enter
    async def close(self) -> None                # Close stdin (EOF)
```

---

### 8. CONFIGURATION (`cliide2/config/`)

Layered YAML + env, profile system, corrupt recovery.

**Module files:**
```
config/
  loader.py         # Multi-layer config loading (global + project + env)
  profile.py        # Profile system (isolated environments)
  preset.py         # Permission presets, model presets
  migrate.py        # Config schema migrations
  recovery.py       # Corrupt config recovery (timestamped .bak + fallback)
```

**Config hierarchy** (highest -> lowest precedence):
1. Environment variables (`CLIIDE2_` prefixed)
2. CLI arguments
3. Per-project config (`.cliide2.yaml` in project root)
4. Profile config (`~/.cliide2/profiles/<name>/config.yaml`)
5. Global config (`~/.cliide2/config.yaml`)
6. Built-in defaults

**Config structure:**

```yaml
# ~/.cliide2/config.yaml

model:
  default: "ollama/llama3.1:8b"  # provider/model format
  fallback_chain:
    - "ollama/llama3.1:8b"       # primary
    - "llama-cpp/mixtral:8x7b"   # fallback

providers:
  - name: ollama
    url: "http://127.0.0.1:11434"
    api_key: null
    timeout: 120
    streaming: true
  - name: llama-cpp
    url: "http://127.0.0.1:8080"
    api_key: null
    timeout: 120
    streaming: true

discovery:
  auto_scan: true                 # Scan common ports on startup
  scan_ports: [11434, 8080, 8000, 5173]
  ttl_seconds: 300               # Cache TTL

permission:
  mode: "dev"                     # "safe", "dev", "auto"
  rules:
    - action: "edit"
      path_pattern: "**/*.py"
      policy: "auto"
    - action: "bash"
      policy: "ask"
    - action: "write"
      path_pattern: ".env*"
      policy: "deny"

agent:
  max_iterations: 50
  doom_threshold: 3
  compaction_threshold: 0.85
  compaction_model: null          # Use default model if null

tui:
  theme: "dark"
  font_size: 14
  show_tokens: true
```

---

### 9. PERMISSION SYSTEM (`cliide2/permission/`)

Wildcard rules, presets, confirmation dialogs.

**Module files:**
```
permission/
  rules.py          # Wildcard-based permission rules
  dialog.py         # Confirmation dialogs (TUI)
  preset.py         # Safe mode presets ("safe", "dev", "auto")
  manager.py        # PermissionManager — check/ask/deny per tool call
```

**Permission presets:**

```python
PERMISSION_PRESETS = {
    "safe": {
        "read": "auto",
        "edit": "ask",
        "bash": "ask",
        "write": "ask",
        "delete": "deny",
        "external_directory": "deny",
    },
    "dev": {
        "read": "auto",
        "edit": "auto",
        "bash": "ask",
        "write": "auto",
        "delete": "ask",
        "external_directory": "ask",
    },
    "auto": {
        "read": "auto",
        "edit": "auto",
        "bash": "auto",
        "write": "auto",
        "delete": "ask",
        "external_directory": "auto",
    },
}
```

**Wildcard rules** (from OpenCode):

```python
class PermissionRule:
    action: str        # "edit", "bash", "read", "write", "delete"
    path_pattern: str  # glob pattern, e.g. "**/*.py", ".env*"
    policy: str        # "auto", "ask", "deny"

class PermissionManager:
    """Check permissions with wildcard matching."""

    async def check(self, action: str, path: str = None) -> str:
        # Match against rules (most specific pattern wins)
        # Fall back to preset policy
        # Return "auto", "ask", or "deny"

    async def confirm(self, action: str, path: str = None) -> bool:
        # Show confirmation dialog in TUI
        # Return True if user approved
        # Support "remember for this session" option
```

---

### 10. ERROR HANDLING (`cliide2/error/`)

Structured error types, retry with backoff, escalation.

**Module files:**
```
error/
  types.py          # Structured error types (17 kinds, a la Grok Build)
  retry.py          # Retry with exponential backoff
  escalation.py     # User escalation for persistent failures
  classifier.py     # Error classification (retryable vs terminal)
```

**Error types** (from Grok Build, 17 kinds):

```python
@dataclass
class ToolError:
    kind: ToolErrorKind
    detail: str            # Model-facing message
    source: Exception | None  # Causal chain for logs
    metadata: dict | None  # Structured metadata

class ToolErrorKind(Enum):
    NOT_IMPLEMENTED = "not_implemented"
    INVALID_ARGS = "invalid_arguments"
    NOT_FOUND = "not_found"
    PERMISSION_DENIED = "permission_denied"
    UNAUTHORIZED = "unauthorized"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    RATE_LIMITED = "rate_limited"
    SERVICE_UNAVAILABLE = "service_unavailable"
    NETWORK_ERROR = "network_error"
    EXECUTION_ERROR = "execution_error"
    TERMINAL_ERROR = "terminal_error"
    CONTEXT_OVERFLOW = "context_overflow"
    AUTH_ERROR = "authentication_error"
    PROVIDER_ERROR = "provider_error"
    BEHAVIOR_UNSUPPORTED = "behavior_version_unsupported"
    CUSTOM = "custom"

    @property
    def is_retryable(self) -> bool:
        return self in (
            ToolErrorKind.TIMEOUT,
            ToolErrorKind.RATE_LIMITED,
            ToolErrorKind.SERVICE_UNAVAILABLE,
            ToolErrorKind.NETWORK_ERROR,
        )

@dataclass
class LLMError:
    kind: LLMErrorKind
    detail: str
    provider: str | None
    is_retryable: bool

class LLMErrorKind(Enum):
    RATE_LIMIT = "rate_limit"
    AUTH = "authentication"
    CONTEXT_OVERFLOW = "context_overflow"
    PROVIDER_ERROR = "provider_error"
    NETWORK = "network"
    TIMEOUT = "timeout"
```

**Retry with backoff:**

```python
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 1.0     # seconds
    max_delay: float = 30.0
    jitter: bool = True

    async def execute(self, fn: Callable, *args, **kwargs):
        for attempt in range(self.max_attempts):
            try:
                return await fn(*args, **kwargs)
            except (ToolError, LLMError) as e:
                if not e.is_retryable:
                    raise
                if attempt == self.max_attempts - 1:
                    raise
                delay = min(self.base_delay * (2 ** attempt), self.max_delay)
                if self.jitter:
                    delay *= random.uniform(0.5, 1.5)
                await asyncio.sleep(delay)
```

---

### 11. TUI (`cliide2/tui/`)

Textual-based terminal UI, event-driven rendering.

**Module files:**
```
tui/
  app.py            # Textual application entry point
  layout.py         # Main layout (chat, tool output, status bar)
  chat.py           # Chat panel (messages, streaming tokens)
  tool_output.py    # Tool result panel (collapsible, syntax-highlighted)
  status.py         # Status bar (model, tokens, iteration, time)
  input.py          # Input bar (multi-line, command prefix)
  session_list.py   # Session list panel (sidebar)
  events.py         # Event handlers (SessionEvent -> UI update)
```

**Event-driven rendering** (from OpenCode EventV2):
- TUI subscribes to SessionEvent stream.
- Each event type maps to a UI update.
- Agent loop runs independently — UI only reacts to events.

```python
class CLIIDE2App(textual.App):
    """Main TUI application."""

    BINDINGS = [
        ("q", "quit", "Quit"),
        ("ctrl+c", "cancel", "Cancel turn"),
        ("tab", "next_panel", "Next panel"),
        ("s", "list_sessions", "Sessions"),
        ("d", "discover", "Discover endpoints"),
    ]

    def on_mount(self):
        self.subscribe(session_actor, self.handle_event)

    async def handle_event(self, event: SessionEvent):
        match event:
            case TokenEvent(text):
                self.chat_panel.append_token(text)
            case ToolCallEvent(tool_name, args):
                self.tool_panel.show_call(tool_name, args)
            case ToolResultEvent(call_id, result):
                self.tool_panel.show_result(call_id, result)
            case TurnCompleteEvent(final_text, tokens, duration):
                self.status.update(tokens, duration)
                self.input_panel.focus()
            case ErrorEvent(error):
                self.status.show_error(error)
```

---

### 12. CRON + SCHEDULING (`cliide2/cron/`)

Scheduled autonomous tasks (from Hermes).

**Module files:**
```
cron/
  scheduler.py      # Cron job scheduler
  job.py            # Job definition, execution, delivery
  delivery.py       # Output delivery (to session, file, etc.)
```

```python
class CronJob:
    id: str
    name: str
    prompt: str              # Self-contained prompt
    schedule: str            # "30m", "every 2h", cron expression
    model: str | None        # Per-job model override
    deliver: str             # "origin", "local", "all"
    enabled: bool = True
    skills: list[str]        # Skills to load before execution

class CronScheduler:
    """Manage scheduled autonomous tasks."""

    async def create(self, job: CronJob) -> str
    async def list(self) -> list[CronJob]
    async def pause(self, job_id: str) -> None
    async def resume(self, job_id: str) -> None
    async def remove(self, job_id: str) -> None
    async def run(self, job_id: str) -> None
```

---

### 13. MCP SERVER CLIENT (`cliide2/mcp/`)

Connect to external MCP tool servers (from Grok Build).

**Module files:**
```
mcp/
  client.py         # MCP client (stdio + HTTP/SSE transport)
  protocol.py       # MCP protocol types (request, response, notification)
  registry.py       # MCP tool registration into main registry
```

---

## Data Flow: End-to-End Request

```
1. User types prompt in TUI input bar
   |
2. TUI sends PromptCommand to SessionActor via asyncio.Queue
   |
3. SessionActor admits prompt to durable inbox (SQLite)
   |
4. AgentLoop starts:
   |
   a. Load message history from SessionStore
   b. Build system prompt via ContextBuilder:
      - Base prompt (agent identity)
      - Memory facts (persistent)
      - Project context (AGENTS.md, etc.)
      - Skills (on-demand, keyword-matched)
      - Workspace snapshot (git status)
   c. Get available tools via ToolRegistry:
      - Filter by check_fn (service gate)
      - Filter by permissions (wildcard rules)
      - Export JSON Schema for LLM
   d. Resolve model via ProviderRegistry:
      - Primary endpoint
      - Fallback chain on error
   |
5. Send request to LLM (OpenAI-compatible /v1/chat/completions)
   |
6. Stream events:
   - Token events -> TUI renders in real-time
   - Tool call events -> recorded in durable inbox
   |
7. Execute tools:
   - Doom loop check (3 identical calls -> escalation)
   - Permission check (auto/ask/deny)
   - Tool execution (async, parallel if independent)
   - Result recorded in durable inbox
   - Tool result events -> TUI shows output
   |
8. Loop until final text response or max iterations
   |
9. Check compaction threshold (85%) -> two-pass compaction if needed
   |
10. Promote durable inbox entries to visible messages
    |
11. Turn complete -> focus returns to input bar
```

---

## Auto-Discovery Deep Dive

**Discovery flow:**

```
User action:  cliide2 discover 127.0.0.1:11434
               OR
               Config: providers: [{ url: "http://127.0.0.1:11434" }]
               OR
               Startup: auto_scan: true (probes 11434, 8080, 8000, 5173)

Discovery steps:

  1. DNS / IP resolution
     - If hostname, resolve to IP
     - If IP, use directly

  2. TCP connectivity check
     - Connect to port with short timeout (2s)
     - If port closed, mark as down, skip

  3. HTTP health probe
     - GET / (health endpoint)
     - Accept any 2xx response
     - Capture response headers (server identifier)

  4. Model listing (OpenAI standard)
     - GET /v1/models
     - Parse response: { data: [{ id: "llama3.1:8b", ... }] }
     - Extract model IDs, sizes

  5. Model listing (Ollama legacy fallback)
     - If /v1/models fails, try GET /api/tags
     - Parse: { models: [{ name: "llama3.1:8b", ... }] }

  6. Chat capability test (optional)
     - POST /v1/chat/completions with minimal message
     - Verify streaming works (SSE response)
     - Measure latency

  7. Cache result
     - Write to ~/.cliide2/cache/discovery/127.0.0.1_11434.json
     - Keyed by endpoint address
     - TTL: 300s (configurable)

  8. Register in ProviderRegistry
     - Add as available endpoint
     - Set as primary if first discovered
     - Link models to endpoint

  9. UI notification
     - TUI shows discovery result:
       "Discovered Ollama at 127.0.0.1:11434"
       "Models: llama3.1:8b, mixtral:8x7b, codellama:70b"

Periodic refresh:
  - Background task checks TTL every 60s
  - If TTL expired, re-discover silently
  - If endpoint gone, mark as down, try fallback
```

**Discovery cache format:**

```json
{
  "endpoint": "http://127.0.0.1:11434",
  "server": "ollama",
  "healthy": true,
  "last_discovered": "2026-08-15T06:30:00Z",
  "ttl_seconds": 300,
  "models": [
    {
      "id": "llama3.1:8b",
      "name": "llama3.1:8b",
      "size": 4108916658,
      "digest": "sha256:abc123..."
    },
    {
      "id": "mixtral:8x7b",
      "name": "mixtral:8x7b",
      "size": 26537088000,
      "digest": "sha256:def456..."
    }
  ]
}
```

---

## Directory Structure

```
cliide2/
├── pyproject.toml
├── README.md
├── ARCH.md                        # This file
├── AGENTS.md                      # Project instructions
├── cliide2/
│   ├── __init__.py
│   ├── __main__.py                # Entry point
│   │
│   ├── provider/                  # LLM provider + auto-discovery
│   │   ├── __init__.py
│   │   ├── registry.py
│   │   ├── discovery.py
│   │   ├── endpoint.py
│   │   ├── stream.py
│   │   ├── fallback.py
│   │   └── cache.py
│   │
│   ├── tool/                      # Tool system
│   │   ├── __init__.py
│   │   ├── registry.py            # AST discovery + disk cache
│   │   ├── schema.py              # Pydantic -> JSON Schema
│   │   ├── base.py                # ToolBase ABC
│   │   ├── permission.py
│   │   ├── mcp.py                 # MCP client
│   │   ├── packs.py
│   │   └── builtin/               # Built-in tools (self-registering)
│   │       ├── __init__.py
│   │       ├── read_file.py
│   │       ├── write_file.py
│   │       ├── patch.py
│   │       ├── search_files.py
│   │       ├── terminal.py
│   │       ├── process.py
│   │       ├── session_search.py
│   │       ├── skill_view.py
│   │       ├── memory.py
│   │       └── todo.py
│   │
│   ├── agent/                     # Agent loop
│   │   ├── __init__.py
│   │   ├── loop.py
│   │   ├── session_actor.py
│   │   ├── compaction.py
│   │   ├── doom_loop.py
│   │   ├── durable_inbox.py
│   │   ├── delegation.py
│   │   └── sampler.py
│   │
│   ├── session/                   # Session management
│   │   ├── __init__.py
│   │   ├── store.py               # SQLite CRUD + FTS5
│   │   ├── message.py
│   │   ├── search.py
│   │   ├── context.py
│   │   ├── events.py
│   │   └── actor.py
│   │
│   ├── context/                   # System prompt assembly
│   │   ├── __init__.py
│   │   ├── builder.py
│   │   ├── memory.py
│   │   ├── skills.py
│   │   ├── project.py
│   │   ├── workspace.py
│   │   └── prompt.py
│   │
│   ├── file/                      # File operations
│   │   ├── __init__.py
│   │   ├── read.py
│   │   ├── write.py
│   │   ├── patch.py
│   │   ├── search.py
│   │   ├── concurrency.py
│   │   └── util.py
│   │
│   ├── terminal/                  # Shell integration
│   │   ├── __init__.py
│   │   ├── foreground.py
│   │   ├── background.py
│   │   ├── pty.py
│   │   ├── env.py
│   │   └── process.py
│   │
│   ├── config/                    # Configuration
│   │   ├── __init__.py
│   │   ├── loader.py
│   │   ├── profile.py
│   │   ├── preset.py
│   │   ├── migrate.py
│   │   └── recovery.py
│   │
│   ├── permission/                # Permission system
│   │   ├── __init__.py
│   │   ├── rules.py
│   │   ├── dialog.py
│   │   ├── preset.py
│   │   └── manager.py
│   │
│   ├── error/                     # Error handling
│   │   ├── __init__.py
│   │   ├── types.py
│   │   ├── retry.py
│   │   ├── escalation.py
│   │   └── classifier.py
│   │
│   ├── tui/                       # Terminal UI
│   │   ├── __init__.py
│   │   ├── app.py
│   │   ├── layout.py
│   │   ├── chat.py
│   │   ├── tool_output.py
│   │   ├── status.py
│   │   ├── input.py
│   │   ├── session_list.py
│   │   └── events.py
│   │
│   ├── cron/                      # Scheduled tasks
│   │   ├── __init__.py
│   │   ├── scheduler.py
│   │   ├── job.py
│   │   └── delivery.py
│   │
│   ├── mcp/                       # MCP protocol
│   │   ├── __init__.py
│   │   ├── client.py
│   │   ├── protocol.py
│   │   └── registry.py
│   │
│   ├── cli/                       # CLI commands
│   │   ├── __init__.py
│   │   ├── main.py
│   │   ├── discover.py
│   │   ├── scan.py
│   │   ├── model.py
│   │   ├── session.py
│   │   └── config.py
│   │
│   └── util/                      # Shared utilities
│       ├── __init__.py
│       ├── async_.py
│       ├── fs.py
│       └── log.py
│
├── skills/                        # Default skills
│   ├── coding.md
│   ├── debugging.md
│   └── testing.md
│
├── tests/
│   ├── test_provider.py
│   ├── test_tool_registry.py
│   ├── test_agent_loop.py
│   ├── test_session.py
│   ├── test_file_ops.py
│   ├── test_terminal.py
│   ├── test_config.py
│   ├── test_permission.py
│   ├── test_error.py
│   ├── test_discovery.py
│   └── ...
│
└── docs/
    ├── architecture.md
    ├── tools.md
    ├── skills.md
    └── contributing.md
```

---

## Patterns Checklist (40+ from 3 projects)

Each pattern is mapped to a module:

| # | Pattern | Source | Module |
|---|---------|--------|--------|
| 1 | Route decomposition (Protocol/Endpoint/Auth/Framing) | OpenCode | `provider/endpoint.py` |
| 2 | Provider fallback chains + rate-limit detection | Hermes | `provider/fallback.py` |
| 3 | Token streaming with real-time rendering | All | `provider/stream.py` |
| 4 | AST-based tool discovery + disk cache | Hermes | `tool/registry.py` |
| 5 | Service-gated tools (check_fn with TTL) | Hermes | `tool/base.py` |
| 6 | Typed tool I/O (Pydantic -> JSON Schema) | OpenCode | `tool/schema.py` |
| 7 | Permission gating per tool | OpenCode | `tool/permission.py` |
| 8 | MCP compatibility layer | Grok | `tool/mcp.py`, `mcp/` |
| 9 | Durable inbox (record before execute) | OpenCode V2 | `agent/durable_inbox.py` |
| 10 | Explicit continuation loop | OpenCode V2 | `agent/loop.py` |
| 11 | Doom loop detection | OpenCode | `agent/doom_loop.py` |
| 12 | Two-pass compaction | Grok | `agent/compaction.py` |
| 13 | Actor model (per-session async task) | Grok | `agent/session_actor.py` |
| 14 | Subagent delegation (parallel) | Hermes | `agent/delegation.py` |
| 15 | SQLite session store + FTS5 | All | `session/store.py` |
| 16 | Event-driven state (typed events) | OpenCode | `session/events.py` |
| 17 | Session search with context windows | Hermes | `session/search.py` |
| 18 | Context window management | OpenCode | `session/context.py` |
| 19 | Memory system (persistent facts) | Hermes | `context/memory.py` |
| 20 | Skills system (markdown, on-demand) | Hermes | `context/skills.py` |
| 21 | Project context injection (AGENTS.md) | All | `context/project.py` |
| 22 | Workspace snapshot (git status, tree) | All | `context/workspace.py` |
| 23 | Prompt cache as invariant | Hermes | `context/builder.py` |
| 24 | Paginated file reads | All | `file/read.py` |
| 25 | Fuzzy patch (9 strategies) | Hermes | `file/patch.py` |
| 26 | Ripgrep-backed search | All | `file/search.py` |
| 27 | Syntax validation after writes | Hermes | `file/write.py` |
| 28 | Optimistic concurrency | Grok | `file/concurrency.py` |
| 29 | BOM/line-ending preservation | Grok | `file/util.py` |
| 30 | Persistent shell state (dump/replay) | Grok | `terminal/env.py` |
| 31 | Background process lifecycle | All | `terminal/process.py` |
| 32 | PTY mode for interactive tools | Hermes | `terminal/pty.py` |
| 33 | Layered config (global + project + env) | All | `config/loader.py` |
| 34 | Profile system (isolated environments) | Hermes | `config/profile.py` |
| 35 | Corrupt config recovery | Hermes | `config/recovery.py` |
| 36 | Permission presets ("safe", "dev", "auto") | OpenCode | `permission/preset.py` |
| 37 | Wildcard permission rules | OpenCode | `permission/rules.py` |
| 38 | Confirmation dialogs | OpenCode | `permission/dialog.py` |
| 39 | Structured error types (17 kinds) | Grok | `error/types.py` |
| 40 | Retry with exponential backoff | All | `error/retry.py` |
| 41 | User escalation for persistent failures | All | `error/escalation.py` |
| 42 | Error classification (retryable vs terminal) | Grok | `error/classifier.py` |
| 43 | Auto-discovery of LLM endpoints | New | `provider/discovery.py` |
| 44 | Discovery cache with TTL | New | `provider/cache.py` |
| 45 | Port scanning for common LLM servers | New | `cli/scan.py` |
| 46 | Event-driven TUI rendering | OpenCode | `tui/events.py` |
| 47 | "Narrow waist, wide edges" doctrine | Hermes | Design principle |
| 48 | Cron jobs (scheduled tasks) | Hermes | `cron/` |
| 49 | Session-scoped tool availability | Hermes | `tool/registry.py` |
| 50 | Persistent async event loops | Hermes | `util/async_.py` |

---

## Dependencies (exact-pinned, supply-chain hardened)

```toml
# pyproject.toml (dependencies)
requires-python = ">=3.11,<3.14"

dependencies = [
    # HTTP + streaming
    "httpx==0.27.2",              # Async HTTP client
    "aiohttp==3.10.5",            # SSE streaming

    # Data validation
    "pydantic==2.9.2",            # Typed models -> JSON Schema
    "pydantic-settings==2.4.0",   # Settings from env + YAML

    # Terminal UI
    "textual==0.87.1",            # TUI framework
    "rich==13.8.1",               # Rich text rendering

    # CLI
    "typer==0.12.5",              # CLI framework

    # Shell
    "shellingham==1.5.4",         # Shell detection

    # Config
    "pyyaml==6.0.2",              # YAML parsing

    # Database
    "aiosqlite==0.20.0",          # Async SQLite

    # Misc
    "aiofiles==24.1.0",           # Async file I/O
    "typing-extensions==4.12.2",  # Backported types
    "markdown-it-py==3.0.0",      # Markdown rendering
    "python-dotenv==1.0.1",       # .env loading
    "croniter==3.0.3",            # Cron expression parsing
    "distro==1.9.0",              # OS detection
]
```

Optional/lazy-loaded (to reduce install size):
- `ptyprocess` (PTY support)
- `mcp` (MCP protocol client)
- `jupyter-client` (notebook reading)
- `pypandoc` (document conversion)

---

## Entry Points

```
cliide2              # Launch TUI
cliide2 run          # Run agent in current directory
cliide2 discover     # Discover LLM endpoints
cliide2 scan         # Scan common ports on localhost
cliide2 model        # List/set active model
cliide2 session      # List/create/delete sessions
cliide2 config       # View/edit configuration
cliide2 skills       # List/manage skills
cliide2 cron         # Manage scheduled jobs
cliide2 mcp          # Manage MCP servers
```

---

## Build & Test

```bash
# Install in development mode
uv venv
uv pip install -e ".[dev]"

# Run
python -m cliide2

# Tests
pytest tests/ -v

# Lint
ruff check cliide2/
mypy cliide2/
```
