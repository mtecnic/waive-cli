# Hermes, Grok, OpenCode — CLI/TUI Feature & Layout Summary

Research notes from reading the checked-out sources:

- **Hermes** — `hermes-agent/ui-tui/` (React/Ink TUI over a JSON-RPC Python gateway)
- **Grok Build** — `groqbuild/crates/codegen/xai-grok-pager/` (Rust TUI) + its shipped 24-doc user guide
- **OpenCode** — `opencode/packages/tui/src` (Solid/TS TUI) + `opencode/packages/opencode/src/cli/cmd/`

---

## Grok Build (Rust, `grok`)

### Layout

The cleanest model of the three. Full-screen TUI with three zones:

1. **Scrollback** (main conversation area): every tool call, file edit, and command
   streams in as a *collapsible entry*. You can fold/expand individual entries,
   pin folds while the model keeps streaming, toggle raw markdown, and open any
   entry fullscreen with `Enter`.
2. **Prompt** (bottom composer): multiline, image paste/drag-drop chips, `!` shell mode.
3. **Shortcuts bar** (very bottom): *contextual* key hints that change based on which
   pane is focused, whether the agent is running, and what entry is selected.

There is a **welcome screen** (resume picker, new-worktree dialog, Claude-settings import)
before a session starts, and an **Agent Dashboard** (`Ctrl+\`): a live roster of all
top-level sessions, rows sorted by state (Needs input → Working → Idle → …) with
animated spinner glyphs, per-row peek/reply/dispatch, pin/rename/stop, and a dispatch
input that doubles as a search filter (`Ctrl+/` flips it to live-filter mode).

### Standout features

- **Two input modes**: simple (arrows, `Space` focuses prompt, any letter auto-focuses
  and types) and opt-in vim mode, toggled at runtime with `/vim-mode`.
- **Blocking cards** as a first-class concept: the question card, the permission
  prompt, and the cancel-turn panel share one keyboard contract — Tab/Shift+Tab
  walks a card's rows (focus never leaves the card), Esc steps back rung-by-rung,
  and the keyboard can "park" in scrollback so you can read context while the card
  stays on screen. When several are open, the permission prompt has keyboard priority.
- **`Esc Esc`** (within 800 ms) = clear prompt (non-empty draft) or open the rewind
  picker (empty prompt) — clever reuse of one gesture.
- **Session ops**: `/fork`, `/rewind`/`/undo`, `/compact [keep-instructions]`
  (auto-compacts at 85% context, threshold configurable), `/context` (token breakdown
  by category including tool definitions, skills listing, and MCP announcement costs),
  git **worktree** sessions (`Ctrl+N` → choose normal or worktree).
- **Plan mode**, **goals** (`/goal` — completion requires an independent evidence
  review; the goal pauses with concrete gaps if it can't verify), **`/loop`**
  (recurring prompts, min 60 s interval, expire after 7 days), **background tasks**
  (`Ctrl+B` demotes a running turn to background), `/dashboard`.
- **Skills/plugins/marketplace with namespacing**: `/local:commit`, `/user:commit`,
  `/acme:commit` — built-in slash names always win and collisions are badged in the
  menu.
- **Command palette** (`Ctrl+P` / `?`) lists keyboard shortcuts + slash commands + skills.
- **Terminal-aware fallbacks** everywhere: VS Code family terminals get `Ctrl+L` for
  mid-turn interject, `Ctrl+X` for the shortcuts cheatsheet, `Ctrl+D` to quit — the
  app detects the host terminal and rebinds accordingly.
- **Config split**: `~/.grok/config.toml` (agent) + `pager.toml` (UI); AGENTS.md read
  at global/repo/cwd with deeper-path-wins precedence, plus CLAUDE.md compatibility.
- ~60 slash commands. Ones worth stealing even for a small project: `/context`,
  `/doctor`, `/btw` (side question without disturbing the turn), `/minimal` and
  `/fullscreen` render modes.

### Key shortcuts (default/simple mode)

| Action | Key |
|---|---|
| Focus prompt / scrollback | `Tab` / `Tab` |
| Focus prompt from scrollback | `Space` or any letter |
| Nav entries / turns | `Up/Down`, `Shift+Left/Right` |
| Page scroll | PgUp/PgDn |
| Fold/expand entry, all | `Left/Right`, `Shift+E` |
| Copy block / block metadata | `y` / `Shift+Y` |
| Fullscreen entry | `Enter` |
| Raw markdown toggle | `r` |
| Thinking blocks expand | `Ctrl+E` |
| Cancel running turn | `Ctrl+C` (Esc in minimal mode) |
| Interject during turn | `Ctrl+Enter` (alt `Ctrl+I`, `Ctrl+L` in VSCode) |
| Clear prompt / rewind | `Esc Esc` |
| Always-approve (YOLO) | `Ctrl+O` |
| New session (normal/worktree) | `Ctrl+N` |
| Session picker / resume | `Ctrl+S` |
| Agent Dashboard | `Ctrl+\` |
| Model picker | `Ctrl+M` |
| Command palette | `Ctrl+P` / `?` |
| Quit (double-press) | `Ctrl+Q` (`Ctrl+D` in VSCode) |

Destructive actions require a double-press within 1000 ms.

---

## OpenCode (TypeScript, `opencode`)

### Layout

The richest panel-based layout:

1. **Sidebar** (left, 42 cols, `<leader>b` toggles): session title, ID, workspace
   label with live status, share URL, version — and it is a **plugin slot**
   (`sidebar_title` / `sidebar_content` / `sidebar_footer`), so plugins can inject
   into the TUI chrome.
2. **Message stream** (center): reasoning parts, tool parts with collapsed outputs,
   todo items, permission prompts.
3. **Footer/status bar**: cwd + pending permission count (warning color), LSP count,
   MCP connected/error indicators.
4. **Dialog system** for everything: session list, rename, fork-from-timeline,
   diff viewer, model/provider pickers, themes, prompt stash, subagents.

### Standout features

- **Leader-key system** (Space-style leader): all major actions are `<leader>x` —
  `n` new, `l` list, `m` models, `a` agents, `c` compact, `t` themes, `e` external
  editor, `y` copy message, `u` undo message, `r` redo, `q` queued prompts,
  `g` session timeline. The one of the three with a **fully user-remappable**
  keybind config schema.
- **Agent cycling with `Tab`**: `build` (full access) ↔ `plan` (read-only,
  permission-asking), plus a `general` subagent invocable as `@general`;
  `F2`/`Shift+F2` cycles recently used models.
- **Session tree**: sessions have parent/child relationships (subagents = child
  sessions), navigable with `left`/`right`/`up`; quick-switch slots
  `<leader>1`–`9`; fork from any timeline point.
- **Dedicated diff viewer**: `]/[` hunks, `n`/`p` files, `b` file tree,
  split/unified toggle (`v`), single-patch mode (`s`), expand-all (`E`).
- **Prompt stashing** (save/restore drafts), queued-prompt management
  (`<leader>q`), message undo/redo, code-block conceal toggle (`<leader>h`).
- **`opencode run`** headless mode: `--format json` (raw JSON events), `--continue`,
  `--session`, `--fork`, `--model provider/model`, `--agent`, `--attach` (talk to a
  running server — the TUI and `run` are both just clients of a separate server
  process), `--share` (host a session URL), `--variant` (reasoning effort),
  `--mini` (split-footer interactive mode), `--yolo`.
- **CLI surface** (yargs, one command per concern): `run`, `serve`, `attach`,
  `session` (list/delete), `export`, `models`, `providers`, `mcp`, `agent`,
  `auth`, `config`, `db`, `diff`/`patch` (by snapshot hash), `stats`, `upgrade`,
  `github`, `pr`, `console` (web UI).
- **Config**: `opencode.json`, AGENTS.md; LSP-aware.

---

## Hermes (Python + React/Ink TUI, `hermes`)

### Layout

Single-column transcript, no persistent sidebar:

1. **Transcript** (Ink `Static` rows) + a live **streaming assistant row**.
2. **Activity lane** for tool/reasoning status — the transcript stays clean and
   tool runs do not inline.
3. **Queue preview** (queued messages you can edit with `Up`), status bar, input
   line, completion list.

**Architecture worth noting**: the TS TUI is a *dumb client over JSON-RPC* to a
Python gateway (`tui_gateway/`, newline-delimited JSON-RPC over stdio). The UI never
owns session state; it renders events (`message.delta`, `thinking.delta`,
`reasoning.*`, `tool.*`, `status.update`, `notification.*`) and sends commands
(`slash.exec`, `complete.slash`, `complete.path`, `session.*`). It has a gateway
**crash-recovery** policy (3 respawn attempts / 60 s budget) and polls config mtime
every 5 s for live reload (MCP reload on change).

### Standout features

- **Input queueing** as the core busy-mode primitive: while the agent runs, plain
  text *queues* (editable in-place, auto-drains after each response), while
  `/cmd` and `!cmd` execute immediately. `Up/Down` edits the queue before touching
  history.
- **Shell integration in the prompt**: `!cmd` runs a shell command through the
  gateway; `{!cmd}` interpolates its output inline into the draft (queued drafts
  keep the raw text until sent).
- **Busy-input dispatch modes**: queue / steer / interrupt.
- **Approval UX**: `o`/`s`/`a`/`d` quick-pick for once/session/always/deny; clarify
  prompts with numbered choices (single-digit quick-pick, free-text fallback);
  masked prompts for sudo/secrets.
- **`$EDITOR` draft editing**: `Ctrl+G` (or `Alt+G` in VSCode) writes the draft to a
  temp file, suspends the TUI, launches your editor, resumes, and submits.
- **Ambient personality touches**: "charms" activity messages for tools running
  longer than 8 s, kaomoji agent faces, `/fortune`, rotating input placeholders —
  deliberately charming for a long-haul agent.
- **`/replay` + `/replay-diff`**: watch a finished subagent fan-out replay
  (in-memory ring of the last 10 spawn snapshots).
- **Slash commands split** client-side (TUI-owned) vs fall-through to Python
  (`slash.exec` → `command.dispatch`) so aliases, plugins, skills, and registry
  commands are never duplicated in the TUI.
- **Multi-platform gateway**: the same slash commands work over Telegram, Discord,
  Slack, WhatsApp, Signal, Email.

### Slash commands (TUI-owned)

| Group | Commands |
|---|---|
| Core | `/help` `/quit` `/update` `/clear` `/density` `/copy` `/paste` `/details` `/statusbar` `/queue` `/logs` `/history` `/save` `/undo` `/retry` `/steer` `/mouse` `/status` `/title` `/fortune` `/redraw` `/terminal-setup` |
| Session | `/model` `/sessions` `/background` `/image` `/personality` `/compress` `/branch` (fork) `/voice` `/skin` `/indicator` `/yolo` `/reasoning` `/fast` `/busy` `/verbose` `/usage` |
| Ops | `/stop` `/reload-mcp` `/reload` `/browser` `/rollback` `/agents` (tasks) `/replay` `/replay-diff` `/skills` `/reload-skills` `/plugins` `/tools` |
| Other | `/billing` `/credits` `/setup` `/heapdump` `/mem` |

### Input hotkeys (TUI)

| Key | Behavior |
|---|---|
| `Enter` | Submit; empty `Enter` twice interrupts a busy run or sends next queued |
| `Shift+Enter` / `Alt+Enter` | Newline (`\`+`Enter` fallback for no-modifier terminals) |
| `Ctrl+C` | Interrupt active run → clear draft → exit |
| `Ctrl+U`/`Ctrl+A`/`Ctrl+E` | Kill word / start of line / end of line |
| `Ctrl+K` | Delete to end of line |
| `Meta+B` / `Meta+F` | Move by word |
| `Ctrl+V` | Paste (inline, no newline-flattening) |
| `Tab` | Accept completion (slash via `/`, path via `./ ../ ~ / @` tokens; 60 ms debounce) |
| `Ctrl+G` | Edit draft in `$EDITOR` |

---

## What to take for CLIIDE2

### Layout (convergent pattern — adopt it)

```
+ scrollback / transcript (collapsible per-tool-call entries) ---------------+
|  [live streaming assistant row]                                            |
|  [queued-message preview (editable)]                                       |
|  -------------------------------------------------------------------------- |
|  > composer (multiline, @file, !cmd, /menu, image chips)                   |
|  [contextual shortcuts bar - changes with focus/state]                     |
+-----------------------------------------------------------------------------+
```

None of the three keeps a permanent sidebar. Grok puts multi-session in a modal
dashboard, OpenCode in a dialog plus a toggleable info sidebar. A footer with
state indicators (Grok-style) is cheaper than a sidebar for a first pass.

### Non-negotiable interactions (all three have them, so users expect them)

- **Contextual shortcuts bar** at the bottom — highest perceived-quality feature
  per line of code.
- **Tab/focus split** between transcript and prompt; `Esc` never moves focus —
  it is a state machine (Grok: cancel > clear > rewind).
- **Busy-mode input**: queue the input (Hermes) or steer/interrupt (Grok's
  interject) — pick at least one; queueing is the easiest and most loved.
- **Collapsible tool-call entries** with fold/expand-all and a raw-markdown toggle.
- **Fuzzy slash menu** with description + argument hint + source badge
  (built-in / skill / plugin).
- **Session ops**: `/new`, `/resume`, `/rewind`, `/fork`, `/compact` (with
  keep-instructions note), `/context` token breakdown.
- **Permission prompts** with once/session/always/deny and keyboard-only completion.

### Differentiators worth borrowing (pick your niche)

- **Grok**: plan mode, git-worktree sessions, `/context`, double-press guard for
  destructive actions, terminal-detection key rebinding.
- **OpenCode**: leader-key remappable bindings, parent/child session tree,
  subagent navigation, dedicated diff viewer, `--format json` headless mode,
  TUI-as-client-of-server architecture.
- **Hermes**: JSON-RPC split between UI and engine (maps naturally to a Python
  core with no separate-language TUI), input queue, `{!cmd}` interpolation,
  `o/s/a/d` approval keys, `/replay` of subagent work.

### Config surface (uniform across all three)

- Global + project **AGENTS.md** with deeper-path-wins precedence
  (Grok also reads CLAUDE.md for compatibility).
- **UI config separate from agent config** (Grok's `config.toml` / `pager.toml` split).
- **Themes** with a live picker.

### The architectural decision to make early

Monolith TUI (Grok's pager is one process) vs **client/server** (OpenCode and
Hermes both render against a separate process). Client/server buys headless
`run` modes, remote attach, and UI-language freedom at the cost of a protocol.
For CLIIDE2's Python core, a stdio JSON-RPC boundary like Hermes' would let the
TUI be rebuilt or driven by a gateway without touching the agent.
