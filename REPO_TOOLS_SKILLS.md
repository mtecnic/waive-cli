# Tool & Skill Survey: hermes-agent · groqbuild (Grok Build) · opencode

**Date:** 2026 — **Method:** full source walk of tool registries and skill dirs in the three
repos at `/home/dev-ai/development/cliide2/`, plus the local `cliide2/` (ramp) project for the
gap analysis. Every name below was verified against registration code, not docs.

## TL;DR

- All three converge on the same core surface: **read / edit / write / search / shell / web /
  todo / subagent / plan-mode / ask-user / skills / MCP / memory / session search / LSP**.
  That is the "narrow waist" — the parts we already have.
- The interesting edges are where they diverge: **hermes** = skills-as-ecosystem + browser
  automation + kanban multi-agent; **grok** = hashline-anchored edits + lazy MCP meta-dispatch
  + real LSP client + goal/workflow orchestration; **opencode** = Claude-compatible skill
  discovery + output truncation-to-file + typed plugin-tool bridge.
- ramp's actual gaps vs the union: **web search, subagent delegation, LSP, ask/clarify,
  skill authoring, plan mode, output spill, process-lifecycle parity** (we have the rest).

---

## 1. Per-repo inventories

### 1.1 hermes-agent (Nous, Python)

Tools registered in `toolsets.py` (core list) + `tools/*.py`. **~110 tool names**, grouped:

| Group | Tools | Notes / where defined |
|---|---|---|
| files | `read_file`, `write_file`, `patch`, `search_files` | `tools/file_tools.py`, `tools/file_operations.py` |
| terminal | `terminal`, `process`, `close_terminal`, `read_terminal`, `read_window_below`, `open_preview`, `focus_pane` | `tools/terminal_tool.py` (168 KB), `tools/process_registry.py` (132 KB). The GUI affordances are deliberately *not* in the CLI schema ("narrow waist") |
| web | `web_search`, `web_extract`, `x_search` | `tools/web_tools.py` |
| vision / media gen | `vision_analyze`, `video_analyze` (opt-in), `image_generate`, `video_generate`, `xai_video_edit`, `xai_video_extend`, `bfl_flux3_text_to_video`, `bfl_flux3_image_to_video`, `bfl_flux3_keyframes_to_video`, `bfl_flux3_video_continuation`, `bfl_flux3_get_result`, `bfl_flux3_prompting_guide` | `tools/vision_tools.py`, `tools/image_generation_tool.py`, `tools/video_generation_tool.py`, `tools/flux3_video_tool.py` |
| browser | `browser_navigate`, `browser_snapshot`, `browser_click`, `browser_type`, `browser_scroll`, `browser_back`, `browser_press`, `browser_get_images`, `browser_vision`, `browser_console`, `browser_cdp`, `browser_dialog`, `browser_exec` | `tools/browser_tool.py` (226 KB), `browser_cdp_tool.py`, `browser_supervisor.py`, `browser_use_cli.py`; `browser_exec` swaps the whole set when backend is browser-use |
| skills | `skills_list`, `skill_view`, `skill_manage` | `tools/skills_tool.py`, `skill_manager_tool.py`, `skill_linter.py`, `skills_guard.py` |
| planning / memory | `todo`, `memory`, `session_search`, `clarify` | `tools/todo_tool.py`, `memory_tool.py` (55 KB), `session_search_tool.py` (52 KB), `clarify_tool.py` |
| code + delegation | `execute_code`, `delegate_task` | `tools/code_execution_tool.py` (89 KB), `delegate_tool.py` (205 KB — parallel subagents, worktrees, live log) |
| scheduling | `cronjob` | `tools/cronjob_tools.py` (81 KB) |
| MCP | `setup_mcp` (+ dynamic `mcp_*` tools) | `tools/mcp_tool.py` (332 KB), `mcp_oauth*.py` |
| tool discovery | `tool_search` / `tool_describe` / `tool_call` (bridge trio) | `tools/tool_search.py` (41 KB) — search a large tool surface instead of loading all schemas |
| smart home | `ha_list_entities`, `ha_get_state`, `ha_list_services`, `ha_call_service` | `tools/homeassistant_tool.py`, gated on token |
| kanban | `kanban_show`, `kanban_list`, `kanban_complete`, `kanban_block`, `kanban_request_review`, `kanban_request_changes`, `kanban_heartbeat`, `kanban_comment`, `kanban_create`, `kanban_link`, `kanban_unblock`, `kanban_attach`, `kanban_attach_url`, `kanban_attachments` | `tools/kanban_tools.py` (96 KB) — multi-agent coordination board |
| computer use | `computer_use` | `tools/computer_use_tool.py` + `computer_use/` driver, gated on cua-driver (macOS) |
| messaging | `discord`, `discord_admin`, `send_message`, `react_to_message`, `feishu_doc_read`, `feishu_drive_*` (4), `yb_*` (yuanbao, 4), `spotify_*` (7) | `tools/discord_tool.py`, `send_message_tool.py`, `feishu_*.py`, `yuanbao_tools.py` |
| safety infra | `approval`, `write_approval`, `threat_patterns`, `tirith_security`, `url_safety`, `osv_check`, `self_repo_guard`, `spillover/spill_safety`, `checkpoint_manager` | cross-cutting, not model-facing |

**Skills: 197** `SKILL.md` files.
- `skills/` (~97): research (arxiv, grounded-citations, blogwatcher…), software-development
  (plan, spike, dogfood, systematic-debugging, test-driven-development, simplify-code,
  requesting-code-review, python-debugpy, node-inspect-debugger…), github (6: auth, issues,
  PR workflow, code review, issue→PR, repo mgmt), mlops (vllm, llama-cpp, w&b, harness, HF hub),
  note-taking (obsidian), email (himalaya, triage), apple (4), productivity (pdf, docx, xlsx,
  powerpoint, notion, ocr…), media, creative (15: manim, excalidraw, p5js, comfyui, sketch…),
  smart-home, devops, social-media.
- `optional-skills/` (~100): mlops deep (30+: torchtitan, trl, axolotl, tensorrt-llm, faiss,
  chroma, qdrant, unsloth…), finance (9: dcf, lbo, comps, 3-statement…), blockchain (3),
  security (7: web-pentest, oss-forensics, sherlock, godmode, unbroker, 1password,
  dogfood/adversarial-ux-test), autonomous-ai-agents (skills for driving other agents: codex,
  claude-code, opencode, grok, openhands, antigravity…), web-development, data-science,
  gaming, health, mcp.

### 1.2 groqbuild (xAI Grok Build, Rust)

Tools live in `crates/codegen/xai-grok-tools/src/implementations/`. **~20 native tool
families** (multiple namespaces: grok_build, grok_build_concise, grok_build_hashline,
opencode-compat, codex-compat) + a formal `ToolKind` taxonomy
(`tool_taxonomy.rs`, 32 kinds with read-only classification) and a canonical `_meta` wire
envelope. Native tools, from `implementations/grok_build/` + siblings:

| Tool | Kind | Notes / where |
|---|---|---|
| `read_file` / `search_replace` / (write/move/delete/list_dir) | Read/Edit/Write/ListDir | `grok_build/{read_file,search_replace,list_dir}/`; `cursor_rules_on_read.rs` (injects cursor rules on read) |
| **`hashline_read` / `hashline_edit` / `hashline_grep`** | Read/Edit/Search | `grok_build_hashline/` — content-addressed line anchors; bounded recovery for shifted/stale anchors |
| `run_terminal_cmd` (bash) | Execute | `grok_build/bash/mod.rs` (208 KB); shell state persisted & replayed per terminal backend |
| **`lsp`** | Lsp | `lsp/` — full in-process LSP client: workspace open, diagnostics, pull requests, restart, pending |
| **`task`** | Task | `grok_build/task/` — subagents: `admission.rs` (concurrency), `coordinator.rs` + `coordinator_state.rs`, backends; presets `general-purpose`, `explore`, `plan` (`xai-grok-agent/src/discovery.rs`) |
| `todo` | Plan | `grok_build/todo/` |
| `enter_plan_mode` / `exit_plan_mode` | Plan | `grok_build/{enter,exit}_plan_mode/` |
| `ask_user_question` | AskUser | `grok_build/ask_user_question/` |
| `web_search` / `web_fetch` | Web | `web_search/`, `grok_build/web_fetch/` |
| `memory_search` / `memory_get` | Memory | `memory/` (separate search + get tools) |
| `skill` | Skill | `skills/` — discovers `SKILL.md` under `skills/` dirs **mid-session** for touched paths; `<skill>` envelope injection |
| **`search_tool` / `use_tool`** | SearchTool/UseTool | `search_tool/` (BM25 over MCP tool descriptions, fingerprinted cache), `use_tool/` (lazy dispatch to discovered MCP tools, corrective errors for native names) |
| `task_output` / `kill_task` / `wait_tasks` | Background/Wait/Kill | `task_output/`, `grok_build/kill_task/` |
| `monitor` | Monitor | `grok_build/monitor/` |
| `update_goal` / `workflow` / `scheduler` | Goal/Workflow | `grok_build/{update_goal,workflow,scheduler}/` — goal tracking, workflow orchestration, scheduled tasks |
| `image_gen` / `image_edit` / `video_gen` / `deploy_app` | Gen/Deploy | `grok_build/{image_gen,image_edit,video_gen}/`, `deploy_app_stub.rs` |

Supporting crates worth knowing: `xai-fast-worktree` (git worktrees), `xai-grok-mcp`,
`xai-grok-sandbox`, `xai-grok-session-search`, `xai-grok-memory`, `xai-grok-hooks`,
`xai-codebase-graph`, `xai-compaction-transcript`, `ptyctl` (PTY control).
Reminder system pushes `lsp_diagnostics`, `task_completion`, `skill_discovery` proactively
(`reminders/`).

**Skills: 0 shipped.** No `SKILL.md` in the repo — the runtime *discovers* skills from
project/plugin `skills/` dirs and a plugin marketplace, but none are bundled.

### 1.3 opencode (anomaly, TypeScript/Bun)

V1 agent loop (`packages/opencode/src/tool/`) + V2 core (`packages/core/src/tool/`).
Built-ins registered in `packages/opencode/src/tool/registry.ts`:

| Tool | Notes |
|---|---|
| `bash` (shell) | `shell/` dir — persistent shell, background jobs (`background/job`) |
| `read`, `write`, `edit`, `apply_patch` | each with a `*.txt` prompt file; `external-directory.ts` guards out-of-workdir paths |
| `glob`, `grep` | ripgrep-backed |
| `task` | subagent dispatch |
| **`lsp`** | `lsp.ts` — LSP diagnostics integration |
| **`question`** | `question.ts` — structured user Q&A (enabled for app/cli/desktop clients) |
| **`plan` / `plan-enter` / `plan-exit`** | `plan.ts` — explicit plan-mode enter/exit tools |
| `todo` | `todo.ts` + `todowrite.ts` |
| `webfetch`, `websearch` | websearch is provider-gated (exa/parallel flags) |
| **`skill`** | `skill.ts` — invokes a discovered skill |
| `invalid` | returns structured guidance on unknown-tool calls |
| `code-mode` (experimental flag) | `code-mode.ts` — alternate execution mode |
| plugin tools | dynamic: `tool(s)/{js,ts}` files + plugin API `p.tool`; Zod→JSON-Schema at the registry boundary; every output passed through truncation |
| MCP tools | `mcp/` + `mcp/catalog.ts` (V1), `McpCatalog` (V2) |

V2 core built-ins (`core/src/tool/builtins.ts`): `bash, apply_patch, edit, glob, grep,
question, read, skill, todowrite, webfetch, websearch, write` — plus explicit porting TODOs
for `edit fuzzy parity, task, LSP, repo_clone, repo_overview, plan_exit, Rune/code mode`.

**Skills: 0 shipped** (2 test fixtures only: cloudflare, agents-sdk). But the discovery
(`src/skill/index.ts`) is the most permissive in the field: global `~/.claude/skills` +
`~/.agents/skills`, project `.claude`/`.agents` walked **up the tree**, config `skills.paths`,
and remote **`skills.urls`** pulled on demand (`discovery.ts` cache). Duplicate names warn;
frontmatter `name`/`description` required.

---

## 2. Shared capabilities matrix

✅ = present · — = absent · ⚠ = partial/different. Paths relative to each repo root.

| Capability | cliide2 (ramp) | hermes-agent | groqbuild | opencode |
|---|---|---|---|---|
| read file (paged, line-numbered) | ✅ `read_file` | ✅ | ✅ (+cursor-rules injection) | ✅ |
| write file | ✅ `write_file` | ✅ | ✅ | ✅ |
| targeted patch | ✅ `patch` (fuzzy) | ✅ | ✅ `search_replace` | ✅ `edit` + `apply_patch` |
| regex search / glob | ✅ `search_files` | ✅ | ✅ `grep` (+`hashline_grep`) | ✅ `grep` + `glob` |
| shell exec (fg) | ✅ `terminal` | ✅ | ✅ | ✅ `bash` |
| background processes | ✅ `terminal` bg + `process` | ✅ `process` | ✅ task/kill/wait | ✅ background jobs |
| web search | — | ✅ | ✅ | ✅ (provider-gated) |
| web fetch/extract | — (terminal curl only) | ✅ `web_extract` | ✅ `web_fetch` | ✅ `webfetch` |
| todo / task list | ✅ `todo` | ✅ | ✅ | ✅ `todo` |
| memory (persistent facts) | ✅ `memory` | ✅ (55 KB, richer) | ✅ `memory_search`/`memory_get` | — (no native) |
| session search (FTS) | ✅ `session_search` | ✅ (52 KB) | ✅ `xai-grok-session-search` | — |
| subagents / delegation | — | ✅ `delegate_task` (205 KB) | ✅ `task` + coordinator + admission | ✅ `task` |
| plan mode | — | ✅ (skill) | ✅ enter/exit + presets | ✅ enter/exit tools |
| ask / clarify user | — | ✅ `clarify` | ✅ `ask_user_question` | ✅ `question` |
| skills (markdown) | ✅ 3 skills + `skill_view` | ✅ **197** + authoring/lint/guard tools | ⚠ discover-only, none shipped | ⚠ discover-only, none shipped |
| LSP integration | — | — | ✅ full client | ✅ diagnostics |
| MCP | ✅ `mcp_*` wrappers | ✅ (332 KB + OAuth) | ✅ + **lazy meta-dispatch** | ✅ + catalog |
| output truncation / spill | ⚠ (limits in base) | ✅ spill infra | ✅ MCP truncate ctx | ✅ **truncate-to-file** |
| image/video gen | — | ✅ heavy | ✅ (gen kinds) | — |
| browser automation | — | ✅ 12-tool suite | — | — |
| cron / scheduling | ✅ `cron/` (core, not a tool) | ✅ `cronjob` tool | ✅ `scheduler` | — |
| worktrees / git helpers | — | ✅ subagent worktrees | ✅ `xai-fast-worktree` | ✅ git pkg |
| computer use (GUI) | — | ✅ macOS | — | — |
| multi-agent kanban | — | ✅ 14-tool board | — | — |
| goal / workflow tracking | — | — | ✅ | — |
| tool discovery (search a big tool surface) | — | ✅ `tool_search` trio | ✅ `search_tool`/`use_tool` | — (small surface) |
| plugin tools | — | ✅ plugins/ | ✅ plugin marketplace | ✅ file+API plugins |
| prompt caching / frozen system prompt | ✅ (invariant) | — | — | — |

**Conclusion:** ramp's core waist matches all three. Everything in the ✅-shared rows is
commodity; differentiation is in the ✅-exclusive rows.

---

## 3. Top-5 kickass picks per repo (for ramp)

### hermes-agent

1. **`delegate_task` + subagent worktree** (`tools/delegate_tool.py`) — parallel subagents with
   per-agent git worktrees, a live delegation log, and a structured output schema. ramp has
   no subagent primitive at all; this is the single biggest capability gap. The worktree
   isolation is the part most agents get wrong.
2. **Skill ecosystem machinery** (`skill_manage`, `skill_linter.py`, `skills_guard.py`,
   `skill_usage.py`, `skills_hub.py`) — ramp ships 3 read-only skills; hermes can *author,
   lint, guard-provenance and track usage* of skills at runtime. Steal the author + linter +
   usage-tracking, keep our narrow core.
3. **`session_search`** (`session_search_tool.py`) — FTS5 with the "bookend" retrieval pattern
   (first 3 + last 3 messages + match window). ramp's version is younger; the bookend window
   and context-window sizing are worth porting into ours.
4. **`clarify` tool** (`clarify_tool.py`) — a structured "ask the user a disambiguating
   question" tool with a gateway that decides when to interrupt vs proceed. All three repos
   have some form of this; hermes' is the most developed. ramp currently just… asks in text.
5. **`web_search` + `web_extract`** (`web_tools.py`) — we have zero web tools today (users
   must curl through `terminal`, which the permission system treats as bash). Extract-as-markdown
   is the shape we want (feeds the LLM, not the browser).

Runners-up: `kanban_*` (14-tool multi-agent board — future), `execute_code` (sandboxed code
execution — see `code_execution_tool.py`), `checkpoint_manager.py` (file
checkpoints/rollback — pairs well with our patch tool), webhook-safe constrained toolset
pattern (a reduced tool set for untrusted-input sessions — a real prompt-injection defense we
should adopt structurally).

### groqbuild

1. **Hashline-anchored edit** (`grok_build_hashline/`) — read returns lines with
   content-addressed anchors; edits reference anchors, and a bounded-recovery layer handles
   shifted/stale anchors instead of failing. Directly attacks the #1 fragility of LLM edits
   (context drift between read and edit). Complements rather than replaces our fuzzy `patch`.
2. **`search_tool` + `use_tool` lazy MCP dispatch** (`search_tool/`, `use_tool/`) — instead of
   loading every MCP tool schema into context, the model BM25-searches descriptions, then
   dispatches by qualified name, with corrective errors when it calls a native tool's name.
   ramp currently materializes *all* MCP tools as `mcp_*` (schema bloat with many servers);
   this is the fix for scale.
3. **Real LSP client** (`implementations/lsp/`) — workspace open, diagnostics, pull-diagnostics,
   restart, pending-request queue, plus a `lsp_diagnostics` **reminder** that pushes errors
   into the conversation proactively. ramp runs linters only via shell; this closes the
   "did you actually type-check?" gap.
4. **`task` subagent machinery** (`grok_build/task/`) — admission control (concurrency limits),
   a coordinator with persisted coordinator state, pluggable backends, and `kill_task` /
   `wait_tasks` / `task_output` as first-class tools. More disciplined than hermes' monolithic
   delegate; the admission + kill surface is what makes parallel subagents operable.
5. **Plan mode + goal/workflow tracking** (`enter_plan_mode`, `exit_plan_mode`, `update_goal`,
   `workflow`) — explicit plan-mode gating (read-only plan phase, then exit to execute) plus
   goal-update tooling. ramp's `todo` is per-task; this is the per-objective layer on top.

Runners-up: `xai-fast-worktree`, `cursor_rules_on_read.rs` (inject lint/format rules when a
file is read — cheap and effective), canonical tool `_meta` envelope (stable cross-harness
tool identity — useful if we ever speak MCP to other agents), scheduler tool.

### opencode

1. **Output truncation that spills to file** (`tool/truncate.ts` + `truncation-dir.ts`) —
   every tool output over the budget is cut and the remainder written to a file the model can
   `read` on demand. We have limits but no spill file; this is ~200 lines and fixes the
   "tool blew up the context" failure mode cleanly.
2. **Skill discovery that eats the wild** (`src/skill/index.ts`) — scans `~/.claude/skills`,
   `~/.agents/skills`, project dirs **walked upward**, config `skills.paths`, and remote
   `skills.urls` (git/URL pull with cache). ramp only reads four fixed dirs. This makes ramp
   usable with the existing huge community Claude-skill corpus on day one, and the URL-pull
   pattern extends our extension doctrine (skill → plugin → MCP).
3. **`question` tool** (`tool/question.ts`) — a structured question with choices, gated by
   client type. Smaller cousin of hermes' clarify; combined with our permission system this
   is a real UX win for TUI.
4. **`plan` / `plan-exit` tools** (`tool/plan.ts`) — the minimal plan-mode: enter flips to
   read-only, exit requires a plan artifact. Cheaper than grok's full version and a good first
   step toward plan mode for ramp's `todo`-driven flow.
5. **Plugin-tool bridge with schema translation** (`tool/registry.ts::fromPlugin`) — accepts
   tool definitions as JS/TS files or plugin API, converts Zod→JSON-Schema at the boundary,
   normalizes missing args, and runs *every* output through truncation + attachment metadata.
   The shape of our `ToolRegistry` should absorb this: a single boundary where dynamic tools
   are normalized, schema-checked, and output-capped.

Runners-up: `invalid` tool (structured "that tool doesn't exist, here's the real list"
response — cheaper than a failed call), `external-directory.ts` (explicit guard for
out-of-workdir paths — we do this in `resolve_path`, theirs is tool-level), `code-mode`
(experimental alternate execution).

---

## 4. Recommended ramp adoption order

1. **Web tools** (hermes shape): `web_search` + `web_extract` — biggest user-visible gap,
   small surface.
2. **Truncation spill** (opencode): context-safety fix, tiny diff.
3. **Skill authoring + URL discovery** (hermes + opencode): makes the 197-skill hermes corpus
   and the Claude community corpus loadable, and lets users write skills ramp can lint.
4. **`delegate_task`** (hermes, with grok's admission/kill discipline): the delegation
   primitive everything else (research, parallel review, subagent-driven development) builds on.
5. **`clarify`/`question`** (hermes+opencode): one structured ask-user tool wired to
   permissions.
6. **LSP** (grok): start with diagnostics-pull + reminder on tool result; full client later.
7. **Lazy MCP dispatch** (grok): when our MCP tool count starts hurting the prompt budget.
8. **Hashline edits** (grok): experiment behind a flag; our `patch` strategies already own the
   splice — hashline would be a new strategy returning the same character spans.
9. **Plan mode + goal tracking** (opencode then grok): `plan` tool + `todo` layering.

Out of scope for now: browser suite, kanban, media generation, computer use, messaging
platforms — none fit the narrow-waist doctrine; all are reachable via MCP/plugins later.
