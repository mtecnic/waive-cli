<div align="center">

# Waive CLI

**A local-first agentic coding harness.**

### One runtime for the models you run yourself: a terminal agent, a headless runner, a Python SDK and an editor server, on vLLM, llama.cpp or any hosted API.

[![CI](https://github.com/mtecnic/waive-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/mtecnic/waive-cli/actions/workflows/ci.yml)
[![release](https://img.shields.io/github/v/release/mtecnic/waive-cli)](https://github.com/mtecnic/waive-cli/releases)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)](pyproject.toml)
[![Licence](https://img.shields.io/github/license/mtecnic/waive-cli)](LICENSE)
![vLLM](https://img.shields.io/badge/vLLM-ready-6f42c1)
![llama.cpp](https://img.shields.io/badge/llama.cpp-ready-6f42c1)
![MCP](https://img.shields.io/badge/MCP-stdio%20%7C%20HTTP%20%7C%20OAuth-0a7bbb)

<a href="docs/screenshot.svg"><img src="docs/screenshot.svg" alt="A Waive session in the terminal: it reads calc.py and its test, runs the failing test, patches the bug, re-runs the test and explains the fix" width="900"></a>

<sub>A real Waive session, drawn by the app itself: <code>scripts/screenshot.py</code> runs the real TUI and tools against a small project. Only the model's replies are scripted, so the image re-renders exactly.</sub>

[Quick start](#quick-start) · [Run a model](#run-a-model) · [Why Waive](#why-waive) · [What's in the box](#whats-in-the-box) · [Commands](#command-reference) · [Configuration](#configuration) · [Examples](#examples)

</div>

---

Waive lives in your terminal. It reads your code, edits it, runs your tests, fans work out
to parallel subagents in their own git worktrees, and checkpoints your tree so a bad turn
is one `waive undo` away. The same runtime runs headless (`waive run --json`), embedded
(`ramp.sdk`), inside your editor (`waive acp`) or in CI. The difference is where the
thinking happens: on a vLLM or llama.cpp box on your desk or your LAN. **On your own
hardware: no API bill, no code leaving the building, no rate limit but your GPU.**

```bash
git clone https://github.com/mtecnic/waive-cli && cd waive-cli && ./scripts/install.sh
waive setup    # find every model server on your network and give each one a job
waive tui      # start working
```

> [!NOTE]
> **New in 0.5** — ready before you type, and long jobs that don't hold the turn.
> - **Warm start.** When a session opens it checks your models and reads the project at
>   once, instead of on your first prompt. On a local server it also warms the prompt
>   cache, so the first reply skips prefilling the system prompt and tools. While idle it
>   re-checks every provider and tells you when one stops or starts answering.
> - **Long jobs.** `ctrl+b` (or `/bg`) moves a running command to the background. The
>   agent can `watch` it and is woken when it prints a matching line or exits. Remote
>   jobs over `ssh` get a warning before the connection takes them down.
> - **The window the server states.** A model the server doesn't list, or lists without
>   a window, gets its real window from `/tokenize` or a refusal instead of an 8,192-token
>   guess. tensorfold is recognised and measured like vLLM.
>
> From 0.4: background subagents, messages typed mid-turn, and replies that use the free
> window. Every release since 0.2 is in the [changelog](CHANGELOG.md).

## Why Waive

| | |
|---|---|
| 🏠 **Local-first, not local-tolerated** | Built day to day against a LAN of vLLM boxes and a llama.cpp host, with a 27B model and a 262k window as the primary. `waive setup` reads your network's neighbour table, finds the OpenAI-compatible servers in under a second, benchmarks each model briefly, and proposes which one drives, which one runs subagents and which one summarises. |
| ⌨️ **The workflow you already know** | A real TUI with markdown, collapsible tool output and diffs; slash commands; plan mode; shift+tab to step through autonomy modes; `@screenshot.png` in a prompt; hooks (Claude Code's `settings.json` ones too); MCP servers; skills; plugins. Or drive it from Zed, JetBrains or VS Code over the Agent Client Protocol (`waive acp`), from Python (`ramp.sdk`), or from a GitHub Action. It reads the `AGENTS.md`, `CLAUDE.md` or `.cursorrules` your repo already has (and a `CLAUDE.local.md` beside it), and the skills already in `~/.claude/skills`. |
| 🌳 **Subagents that can't trample each other** | Hand out up to a dozen questions in one call; three run at once by default and the rest queue. With `background: true` the orchestrator keeps working while they run, and each result reaches it as a message when it lands — or wakes it if it was idle. Readers can run on a different box from the main model, and Waive says so when they end up on the main model instead. Each writer works in its own git worktree seeded from your working tree, whose diff comes back as a patch. Type while it works and your message reaches the agent at its next step. |
| ⏪ **Checkpoints on every turn** | Before the first tool call of a turn that could change anything, Waive snapshots your git tree, and `waive undo` puts the files back. |
| 📏 **Honest about context** | Local windows are finite and Waive treats them that way: token counts come from the server's own tokenizer, room for the answer is reserved up front, and history is compacted and then trimmed rather than knowingly sending a request that overflows. |
| 🔁 **Fails over instead of falling over** | Every role is an ordered chain of models across boxes, and a dead endpoint costs one slow request rather than every request. Hosted providers slot in as a fallback or a primary: eight have one-word presets, and Vertex and Bedrock take a URL and an `--api`. |
| 🤖 **Works while you don't** | `waive run --json` for scripts and CI, `waive review` and `waive fix-ci` for pull requests, `waive goal --until` to keep going until a command passes, `waive goal --metric` to climb a benchmark, `waive cron` and `waive watch` for unattended work. |
| 🛡️ **Safe by construction** | The model's shell runs in a bubblewrap, Seatbelt or container sandbox, every tool call is journaled before it runs, secrets files are unreadable in every mode, writes outside the workspace are refused, and a cloned repo's config cannot run hooks, add providers or load skills until you `waive trust` it — and can never switch a protection off. |

## Who this is for

People running OpenAI-compatible servers on a desk or a LAN — vLLM, llama.cpp, Ollama,
LM Studio — with tool calling and a window of at least 32,768 tokens (65,536 is the
comfortable floor). Hosted providers work as a fallback or a primary. Linux is where
Waive is built and tested; macOS should work but is untested; Windows runs under WSL
([platforms](#run-a-model)). The event stream
(`waive run --json`, documented field by field in [docs/EVENTS.md](docs/EVENTS.md)) and
the Python SDK (`ramp.sdk`) are the integration surfaces for scripts, CI and embedding. A GitHub
Action (`action.yml`, [docs/github-action.md](docs/github-action.md)) runs tasks,
reviews pull requests and fixes failing runs.

## Quick start

**Requirements:** Python 3.11–3.13, **git** (checkpoints, subagent worktrees and the
archive all use it) and **ripgrep** (for `search_files`). The installer stops without git
and warns without ripgrep, printing the command that installs it — and Waive does the
same at the point of use, naming the command that fixes *this* environment.

There is no PyPI package (the name is taken): install from this repository.

```bash
git clone https://github.com/mtecnic/waive-cli && cd waive-cli
./scripts/install.sh                      # builds .venv, puts `waive` on your PATH
./scripts/install.sh --browser            # + chromium for the browser tool (~150 MB, once)

waive setup                                # find every server here, assign the roles
waive tui                                  # the interactive agent
waive run "add a --verbose flag and a test for it"   # one task, no UI
waive providers add openrouter             # optional: a hosted model as a fallback
```

`waive providers add` takes openrouter, openai, anthropic, gemini, deepseek, groq, mistral
or together; it reads the key from the environment or asks once.

<details>
<summary><b>Installer options</b></summary>

The script syncs the environment from `uv.lock` and links `.venv/bin/waive` (and its
old name, `ramp`) into `~/.local/bin` (or `$RAMP_BIN_DIR`). It installs uv if it is missing — asking first on a
terminal, silently falling back to pip when nobody is there to ask.

| Flag | Does |
|---|---|
| `--browser` | Also install chromium for the `browser` tool |
| `--dev` | Test tooling, plus the chromium the browser tests drive |
| `--scan` | Run `waive scan --auto --yes` when the install finishes |
| `--pip` | Skip uv entirely |
| `--yes`, `-y` | Answer yes to every question |
| `--uninstall` | Remove the `waive` and `ramp` links, `.venv` and any `uv tool` install; `~/.ramp` is left alone |

</details>

> [!TIP]
> `waive setup` is `waive scan --auto`: it probes, benchmarks, proposes roles and writes
> nothing until you accept. `--yes` accepts without the prompt; to skip the timing, run
> `waive scan --auto --no-bench` instead. Then `waive doctor` checks the rest — git and ripgrep, every
> provider, each role's context window, and one tiny tool call to the main model — and
> says what to do about anything it finds.

Worked examples: [first-run](examples/first-run/), [providers](examples/providers/).

## Run a model

Waive talks to any OpenAI-compatible server. Two things decide whether it works well: the
server must do **tool calling**, and the model needs a **big enough window** — about 10k
tokens go to the system prompt and tool definitions before you type anything, so
**65,536 or more** is the comfortable minimum and 32k is workable. `waive doctor` checks
both.

**vLLM** reports its window and needs tool calling switched on:

```bash
vllm serve Qwen/Qwen3-32B --max-model-len 65536 \
  --enable-auto-tool-choice --tool-call-parser hermes
```

**llama.cpp** needs `--jinja` for tool calls; `-c` sets the window it reports:

```bash
llama-server -m model.gguf -c 65536 --jinja --host 0.0.0.0 --port 8080
```

**Ollama and LM Studio** do tool calling but don't report the window they have loaded,
so tell Waive what it is — and on Ollama raise it first, because the default is far too
small for an agent:

```bash
OLLAMA_CONTEXT_LENGTH=65536 ollama serve
waive providers add local --url http://localhost:11434/v1
```

```yaml
providers:
  - name: local
    url: http://localhost:11434
    context_window: 65536      # what the server actually loads
```

LM Studio is the same, with `--url http://localhost:1234/v1` and the context length set
when you load the model. A URL ending in `/v1` is fine either way. A server that states
no window anywhere Waive can ask is assumed to hold 8,192 tokens until you set
`context_window`, and `waive doctor` warns about it.

**Platforms:** Linux is where Waive is built and tested, and the only platform CI runs.
macOS should work but is untested here — the Seatbelt sandbox profile has never run on a
Mac. `waive scan` reads `arp` and `ifconfig` when iproute2 is missing, and still finds
fewer hosts than Linux, so add servers with `waive providers add`. On Windows, use WSL — the shell tool needs a
POSIX terminal.

## What's in the box

- **Edits code with 23 built-in tools.** `read_file`, `write_file`, `delete_file`, `patch`,
  `search_files`, `list_dir`, `terminal`, `process`, `diagnostics`, `todo`, `memory`,
  `session_search`, `skill`, `skill_write`, `delegate`, `tasks`, `exit_plan`, `web_search`,
  `web_fetch`, `browser`, `code_intel`, `ask_user`, `mcp_resources`. `waive tools` lists the 18 offered
  without a session attached; `delegate` and `tasks` are withheld from subagents, `ask_user` from
  unattended runs, `exit_plan` appears in plan mode, and `mcp_resources` only when a
  connected MCP server offers resources or prompts. MCP servers add theirs on top,
  connected in the background — a slow one delays the first request by at most
  `tool.mcp_startup_wait` (3 s). ([mcp](examples/mcp/))
- **Understands code in any language with a language server.** `code_intel` resolves
  definitions, references, renames, hover and a file's symbols: Python through jedi with
  nothing to install, JavaScript/TypeScript through the TypeScript service (it needs
  `node`; a pinned `typescript` is fetched once with npm when the project has none), and
  every other language through whichever LSP server is on PATH -- gopls,
  rust-analyzer, clangd, jdtls, ruby-lsp, lua-language-server, zls -- or one named
  under `code_intel.servers`. `diagnostics` adds that server's errors for the files it
  is asked about.
- **Takes plugins.** `waive plugins add owner/repo` installs a repository that brings
  skills, hooks and MCP servers together (`ramp-plugin.yaml`). Every skill, hook command
  and server command goes through the skill guard first, a high finding stops the
  install, and what it would add is shown before you say yes. Plugins are pinned to the
  commit they came from, listed in `waive doctor`, and can be disabled without removing.
- **Tries several times and keeps the best.** `delegate` with `write: true`, one goal,
  `attempts: N` and a `check` command runs N writer subagents on it in their own
  worktrees -- across the subagent model pool -- runs the check in each, and applies
  only the winner: the smallest change that passed. Nothing a failing attempt did
  reaches your tree. Free on local hardware, where a token costs nothing.
- **Knows the shape of the repository before it searches.** The system prompt carries a
  ranked map of the code: the files with the most recent git activity and the most
  references first, each with its top-level classes (and their methods), functions and
  signatures -- Python read with `ast`; JS/TS, Go, Rust, Java, Kotlin, Scala, C#, Ruby,
  C and C++ by pattern --
  in about 4% of the window. Built once per session so the prompt stays cacheable;
  `code_intel.repo_map: false` leaves it out.
- **Reads more than text.** `read_file` returns PNG, JPEG, GIF and WebP as pictures the
  model sees, and extracts the text of PDF, docx, xlsx, pptx and rtf. `@shot.png` in a
  prompt attaches an image. Vision turns disable thinking, because a reasoning model
  shown a screenshot spends its budget deliberating and returns nothing.
  ([headless-and-json](examples/headless-and-json/))
- **Finds the models on your network.** `waive scan` seeds from the kernel's neighbour
  table, the cache and your configured providers, opens TCP connections to what
  answered, and asks only the survivors for `/v1/models`. ([first-run](examples/first-run/))
- **Drives a browser.** Playwright Chromium, addressed by role and name: the tool
  returns an aria snapshot — literally `button "Sign in"` — and the model clicks
  `role="button", name="Sign in"`. The snapshot is the address book, so nothing goes
  stale on a re-render. ([browser](examples/browser/))
- **Delegates into git worktrees.** A writing subagent gets a real worktree seeded
  from your *working* tree, untracked files included, and its diff is applied back.
  Two subagents told to edit one file are not merged: both run, the first patch lands,
  and the second comes back as a named skip the parent has to answer for. A subagent that
  runs past `agent.delegate_timeout` (300 s) is stopped and asked, once, for what it
  found, and any files it wrote to scratch are named. ([delegation](examples/delegation/))
- **Plans before it acts.** `waive run --plan` and `/plan` withhold every mutating tool;
  the model investigates, writes a plan, and `--execute` hands it off.
  ([plan-mode](examples/plan-mode/))
- **Remembers across sessions.** Full-text search over every message, durable facts
  through `memory`, `waive memory distill` to ask what a finished session taught, and an
  append-only JSONL archive in a git repo you own.
  ([memory-and-distill](examples/memory-and-distill/), [archive](examples/archive/))
- **Reads procedures instead of being told them.** 41 packaged skills, plus the profile's
  own, `skills.paths`, `~/.claude/skills`, `~/.agents/skills`, `~/.openclaw/skills`, and
  a trusted project's `.ramp/skills`. Only the index is in the system prompt; a body is
  fetched when a task matches it. `waive skills add` fetches a skill, scans it, shows what
  it contains and what the scan found, and installs it when you say so; skill edits a
  session proposes wait for `waive skills review`, which shows the diff.
  ([skills](examples/skills/))
- **Is hard to lose work with.** Inside a git work tree, a checkpoint is taken before the
  first tool call of a turn that is not a pure read, and `waive undo` rolls the files back
  to it (ignored files and shell side effects are outside its reach). The tool inbox is
  written before the side effect rather than after. ([permissions](examples/permissions/))
- **Counts context honestly.** `POST /tokenize` for the count and `max_model_len` for
  the window, both from the server; a `~` in the UI marks any number that was estimated
  instead. `/context` shows where the window is going. ([tui-basics](examples/tui-basics/))
- **Works toward a number.** `waive goal --metric` runs your measurement after each turn
  and keeps the turn only when the number improved. ([goal-loops](examples/goal-loops/))
- **Runs unattended.** `waive cron` for a schedule, `waive watch` for file changes; both
  take prompts that must be self-contained, because nobody is there to answer a
  question. ([cron](examples/cron/))
- **Tells you what happened.** `waive usage` for tokens per model, `waive audit` for every
  permission decision, `waive friction` for what the harness refused, broke or dead-ended
  on. ([telemetry-and-usage](examples/telemetry-and-usage/))

## How a request flows

```mermaid
flowchart LR
  P["prompt<br/>run · tui · goal · watch · cron"] --> A["session actor<br/>session/actor.py"]
  A --> L["agent loop<br/>agent/loop.py"]
  L --> B["budget: measure, compact, trim<br/>session/budget.py"]
  B --> C["role chain<br/>provider/fallback.py"]
  C --> E["endpoint + wire<br/>provider/endpoint.py · provider/wire/*"]
  E --> S["stream parser<br/>provider/stream.py · eventstream.py"]
  S --> V["events<br/>session/events.py"]
  V --> R1["TUI<br/>tui/app.py"]
  V --> R2["--json<br/>cli/jsonl.py"]
  V --> R3["headless<br/>cli/headless.py"]
  L --> T["tool call"]
  T --> I["durable inbox<br/>session/store.py"]
  I --> X["registry<br/>tool/registry.py"]
  X --> H["pre_tool hook<br/>tool/hooks.py"]
  H --> PM["permission<br/>permission/manager.py"]
  PM --> RUN["run"]
  RUN --> L
```

A prompt from `cli/main.py` reaches a session, and a session is an asyncio actor: it
owns its state, takes commands on one queue and publishes typed events on another.
There are no locks anywhere in `ramp/session/`. The loop asks `session/budget.py`
whether the request fits — compacting and trimming history when it does not — picks the
chain for the role, and streams through the endpoint and the wire that dialect needs.
The parser turns bytes into events, and every renderer — the TUI, `--json`, the
headless printer — consumes the same event stream, so what you see in one you can parse
in another.

A tool call takes the second leg. It is written to the durable inbox as `executing`
first, so even a refused call leaves a record; then the registry parses it, a
`pre_tool` hook may block, rewrite or decide it, the permission manager decides or asks
about the call as it now stands, and only then does it run. Interrupted calls are
reported on restart -- to the model as well as the user -- not replayed.

Worked examples: [headless-and-json](examples/headless-and-json/),
[tui-basics](examples/tui-basics/).

## Providers, models and roles

```mermaid
flowchart TB
  subgraph config
    PR["providers[]: name · url · api · auth · api_key"]
  end
  PR --> EP["Endpoint (transport)<br/>httpx, timeouts, stall detection, auth"]
  EP --> W{"api:"}
  W -->|"openai (default)<br/>vLLM · llama.cpp · OpenRouter · OpenAI"| WO["wire/openai.py"]
  W -->|anthropic| WA["wire/anthropic.py"]
  W -->|"gemini · Vertex with auth: gcloud"| WG["wire/gemini.py"]
  W -->|"bedrock · SigV4 or bearer key"| WB["wire/bedrock.py"]
  WO & WA & WG & WB --> BYTES["bytes on the wire<br/>tests replay recorded SSE here"]
  BYTES --> EVT["one event type for every dialect"]
```

A provider is a name, a URL and an `api:` — `openai`, `anthropic`, `gemini` or
`bedrock`. `Endpoint` is transport — the client, timeouts, the wait for first output,
error classification — and the wire is dialect: the URL it builds, the headers it signs,
the body it sends, and how the response bytes become events. Every local server speaks
the OpenAI-compatible API, so adding one is a URL.

- **Vertex** is `api: gemini` with `auth: gcloud`, using the ADC credentials already on
  the box.
- **Bedrock** is `api: bedrock`, signed with the AWS credential chain (`auth: aws`,
  optionally a `profile:`) or a bearer key from `AWS_BEARER_TOKEN_BEDROCK`. The region
  comes from the provider, then `AWS_REGION`, then the AWS profile.
- **Keys** may be written plain, as `$ENV:NAME`, or as `$KEYRING:service/user` (with the
  `ramp[keyring]` extra). `waive providers list` prints where a key comes from and never
  the value, and a key that cannot be resolved marks only that provider unavailable.

```mermaid
flowchart LR
  N["neighbour table, cache,<br/>configured providers"] --> T["TCP handshake<br/>kill dead ports"]
  T --> H["GET /v1/models<br/>survivors only"]
  H --> B["bench, on by default:<br/>16-token decode + ~3k-token prefill"]
  B --> R["--auto: propose roles<br/>main · subagent · mechanical"]
  R --> Y{"accept?"}
  Y -->|yes| C["write config"]
  Y -->|no| Z["write nothing"]
  H -. never .-> X["hosted providers<br/>excluded from assignment"]
```

Scanning is staged because probing every port over HTTP asks a question the TCP
handshake already answered. Measured over one /24 with 26 neighbours across ten ports:
260 connect probes in 0.37 s, then 12 HTTP probes in 0.20 s. The default port list is 13
long today, so the same sweep is a third larger. Each model is then benchmarked — a
16-token decode and a short prefill — unless you pass `--no-bench`. `--auto` turns the
results into a role proposal: `main` takes the largest window, `subagent` prefers a box
`main` is not on, and `mechanical` must still hold what `main` produces because its
input is main's transcript. The reasons are printed, nothing is written until you accept
(`--yes` accepts for you), and an address that is not on your LAN is never assigned a
role — a scan should not silently start spending money. `--prune` drops local providers
that no longer answer; `--deep` sweeps the whole range.

```yaml
providers:
  - name: lan
    url: http://192.0.2.10:8000
  - name: openrouter
    url: https://openrouter.ai/api
    api_key: $ENV:OPENROUTER_API_KEY

model:
  roles:
    main: [lan/Qwen3.8-27B-NVFP4, openrouter/anthropic/claude-sonnet-4]
    subagent: [lan/Qwen3.8-27B-NVFP4]
    mechanical: [lan/Qwen3.8-27B-NVFP4]
```

Each role is an ordered chain: the first entry is the primary and the rest are that
role's fallbacks. Every chain member is resolved against what its endpoint actually
serves before it is needed, so failover does not discover the name was wrong. In the
TUI, `/model 192.0.2.42` borrows a model from another box for one session without
touching your config.

Worked examples: [providers](examples/providers/), [first-run](examples/first-run/).

## In your editor

`waive acp` speaks the [Agent Client Protocol](https://agentclientprotocol.com) on
stdio, so an editor that hosts ACP agents runs Waive as its agent: prompts from the
editor's panel, streamed answers and thinking, each tool call with its kind and the
file it touches, the todo list as a plan, permission questions as the editor's own
dialog, and stored sessions loaded with their history. In Zed:

```json
{ "agent_servers": { "waive": { "command": "waive", "args": ["acp"] } } }
```

`waive serve --socket PATH` is the same protocol on a Unix socket, for a long-lived
agent several clients can reach.

## Embedding Waive

`ramp.sdk` runs the same agent loop from Python. Events are the dicts `waive run --json`
prints, so one parser serves the CLI and the library:

```python
import asyncio
from ramp.sdk import Session

async def main() -> None:
    async with Session.open("path/to/repo", mode="auto") as session:
        async for event in session.stream("add a --verbose flag"):
            if event["type"] == "text_delta":
                print(event["text"], end="")
        result = await session.run("now write its test")
        print(result.outcome, result.files_changed)

asyncio.run(main())
```

`approve=` answers permission questions: `True`, `False` (an unattended run), or a
function of the request. `ramp.sdk.run(prompt, workdir)` is the one-shot form, and
`ramp.testing.scripted` drives a session with no model at all. The stream's format is
versioned (`schema_version` on the opening line) and every field is listed in
[docs/EVENTS.md](docs/EVENTS.md); a test fails when the two disagree. The browser tool
is an extra (`pip install 'ramp[browser]'`, or `./scripts/install.sh --browser`), so
embedding Waive does not pull in Playwright.

## Working toward a number

```mermaid
flowchart TD
  S["measure a baseline"] --> T["run a turn"]
  T --> G{"touched the metric's files,<br/>or --until failed?"}
  G -->|yes| U["revert to best · plateau + 1"]
  G -->|no| M["run --metric CMD"]
  M --> Q{"strictly better?"}
  Q -->|yes| K["keep · new best · reset plateau"]
  Q -->|no| U
  K --> P{"target, plateau limit<br/>or turn budget reached?"}
  U --> P
  P -->|no| T
  P -->|yes| E["settle on the best tree, report it"]
```

```bash
waive goal "make the failing tests pass" --until "pytest -q" --turns 12
waive goal "shrink the p50" --metric "python bench.py" --minimize --target 120 --plateau 4
```

`--until CMD` makes the stopping condition objective: without it, Waive spends a turn of
its own asking the model whether the work is done, because a model asked to declare
itself finished mid-answer says "done" about unfinished work.

`--metric CMD` needs exactly one of `--minimize` or `--maximize`. The command must exit
0; Waive reads the last `metric=<n>` it prints, or failing that the last number. A turn
is kept only when it is strictly better, and otherwise the tree is reverted to the best
one seen. A turn that edits a file the metric command names is reverted without being
measured, and with `--metric`, `--until` becomes a gate every kept turn must pass.
`--plateau K` (default 3) stops after K turns without improvement; `--turns` (default
25) is the overall budget.

`/goal` runs the `--until` form inside the TUI; the metric loop is a shell command.

Worked example: [goal-loops](examples/goal-loops/).

## Safety

**One dial for autonomy.** Four modes, least to most autonomous:

| Mode | `--mode` also takes | Config file | Reads | Edits in workspace | Shell | Network | Delete |
|---|---|---|---|---|---|---|---|
| `plan` | | `plan` | ✅ | notes files only | ask | ✅ | ❌ |
| `manual` | `safe` | `safe` | ✅ | ask | ask | ask | ❌ |
| `normal` | `dev` | `dev` | ✅ | ✅ | ask | ✅ | ask |
| `auto` | | `auto` | ✅ | ✅ | ✅ [except catastrophic](#when-auto-still-asks) | ✅ | ✅ |

shift+tab in the TUI steps one mode toward `auto` and wraps back to `plan`; `/mode`
jumps straight to one. Plan mode withholds every mutating tool outright rather than
asking, which is why it can run unattended. Writes outside the workspace are refused in
every mode; the session's scratch directory is the one exception.

### When `auto` still asks

`auto` means never ask — with one exception: an action no checkpoint can undo. The
risk classifier still flags what it sees, and in `normal` and `manual` every finding
turns the answer into a question. In `auto` only these do:

| Finding | Typical trigger |
|---|---|
| `catastrophic` | `rm -rf .` / `~` / `/` / a repo or its `.git`, `rm -rf "$DIR"`, `find . -delete`, `git clean -fdx`, a force-push, delete or mirror of `main`/`master`/`release/*`, `gh repo delete`, `terraform destroy`, `kubectl delete ns`, `mkfs`, `dd of=/dev/…` |
| `protected_path` (ask tier) | a secret-looking path Waive could not pin, such as `cat "$DIR/.env"` |

Everything else runs unattended in `auto` and is recorded with its findings in
`waive audit`:

| Finding | Typical trigger |
|---|---|
| `destructive` | `rm -rf build`, `git checkout -- <files>`, `git reset --hard`, `> existing.txt` |
| `publishes` | `git push`, `npm publish`, `docker push`, `curl -X POST` to another machine |
| `fetches_and_executes` | `curl … \| bash`, `bash <(curl …)` |
| `env_injection` | `sudo`, `LD_PRELOAD=…`, `env -i` |
| `opaque_shell` | a command Waive cannot read: `eval "$x"`, one that does not parse |

A send to your own machine is not publishing: `curl` or `wget` whose every URL is
loopback (`127.0.0.1`, `localhost`, `::1`) is not flagged. A command that touches a
pinned protected path — `cat .env`, `ls ~/.ssh`, `echo … >> ~/.bashrc` — is not asked
about at all: it is refused, in every mode (see below). In an interactive `auto`
session the first web search does not ask for consent either; an unattended run still
refuses it unless `web.consent: allow` is set.

Switching to `auto` — with shift+tab, `/mode`, or the dialog's **Auto mode** — answers
every question already waiting that `auto` would not ask, including the one on screen.

`permission.reviewer: veto` adds a second look on your own hardware: every flagged
command `auto` would run unasked goes to a reviewer model (`permission.reviewer_model`,
else the mechanical role) with the task it serves, and a `DENY` refuses it with the
reason, which the model reads. `advise` only records its opinion in `waive audit`, and a
catastrophic question shows the reviewer's view either way. A reviewer that cannot
answer within 30 s gives no opinion and the decision stands.

The prompt offers four answers:

- **Allow once** — this call only.
- **Always this** — for the rest of the session. When a `destructive` or `publishes`
  finding is the only reason for the question, this covers the *program* behind it —
  approving `git checkout -- a.py` also covers `git checkout -- b.py`, but not
  `git push` — and the prompt says exactly what it will cover. For the other findings,
  and in modes where the shell asks anyway, it covers the exact command.
- **Deny**.
- **Auto mode** — switch the session to `auto` and allow this call. Not offered when
  the session is already in `auto` or in plan mode.

Set `permission.remember_mode: true` to reopen the TUI in the last mode you chose for
a workspace (never plan mode, and never over `--auto`, `--safe` or `--plan`).

`/approve` lists what is standing and `/approve clear` drops it; `/approve bash publishes`
pre-approves a finding for the session. To stop being asked about one for good, name it
in `permission.accept_findings` in your own config — a project's config cannot.
`waive audit` shows every question and answer, under the mode it was asked in.

- **Rules are `action` + `path_pattern` + `policy`,** and the most specific rule wins,
  not the first or last written. A rule can allow or deny a class of calls without
  changing the mode.
- **The model's shell runs in a sandbox** when one is available: bubblewrap on Linux,
  `sandbox-exec` on macOS. The filesystem is read-only except the workspace (and, for a
  writer subagent, the repository's `.git` it commits into), the session scratch
  directory, `/tmp` and the tool caches that already exist (`~/.cache`, `~/.npm`,
  `~/.cargo`, `~/go`, `~/.local/share/uv` …). Secrets — `~/.ssh`, `~/.aws/credentials`,
  `.env` files in the workspace — are hidden, and `.git/config` and `.git/hooks` stay
  read-only, so a command cannot plant code that runs later as you. Processes and the
  network are shared with the host, so background servers, `kill <pid>` and installs
  keep working. `sandbox.network: allowlist` (bubblewrap) closes the network too:
  each command gets its own network namespace and reaches out only through Waive's
  proxy, to the hosts in `sandbox.network_allow` (package registries and git hosts by
  default; `*.example.com` and `*` work). A refused host tells the model which setting
  to ask you about; a background server is then reachable only from the command that
  started it. `waive doctor` and the
  session's first status line say which sandbox is active, or that there is none —
  then the line is a warning in `auto`. Install bubblewrap
  (`apt install bubblewrap`) to get one on Linux. `sandbox.backend: none` turns it off;
  `sandbox.writable` adds paths. `sandbox.backend: container` with
  `sandbox.container.image` runs every command in one docker or podman container per
  session instead, with `--cap-drop ALL`, the workspace mounted at its own path and
  nothing else of the host. Your own `!` commands, hooks and `--until` checks are
  yours, and are not sandboxed. A project's config cannot set any `sandbox.*` key.
- **Protected paths come in two tiers.** Secrets files — `.env`, keys, credentials — are
  never read or written by any tool in any mode, and the shell classifier honours the
  same registry, so `read_file .env` and `cat .env` give one answer. Guarded files —
  `.git/config` and hooks, Waive's own config and database, shell startup files — may be
  read but never written. Symlinks are resolved first. Only `permission.unprotect` in
  your own config lifts either — a project's config cannot.
- **A project `.ramp.yaml` may only lower the mode,** never raise it, its `policy: auto`
  rules are dropped, and it can never lift a protection — `permission.unprotect`,
  `permission.accept_findings`, `terminal.env_passthrough` and turning off redaction are
  ignored in a project file, trusted or not. Its executable keys — hooks, skill paths
  and `.ramp/skills`, providers, archive, the web URL, the telemetry endpoint, plan
  notes, profile — do nothing until `waive trust` has been run in that directory, and
  changing them asks again. Cloning a repository must not be code execution.
- **Nothing leaves the machine unasked.** Model traffic goes where you point it; the one
  shipped default that reaches a third party — web search — asks before its first query.
- **Child processes get an allowlisted environment,** never `os.environ`
  (`terminal.env_passthrough` widens it). Harness-owned spawns (git, ripgrep) keep the
  full environment on purpose: their arguments are Waive's, not the model's.
- **Tool output is redacted before it is stored,** so a credential a command prints does
  not reach the model or the database (`security.redact_tool_results`, on by default).
- **Shell-risk findings are harness-owned labels** from a closed set, never command
  text, because the dialog that renders them is the user's approval prompt and a
  finding carrying attacker text would be a channel into it.
- **Permission asks are serialised.** Four subagents racing on one modal means the user
  answers the last dialog for all of them.
- **Mutating tool calls run alone.** Consecutive non-mutating calls overlap; a call
  that writes waits for everything before it, so "edit, then run the tests" happens in
  that order.
- **Loop hygiene advises, never vetoes.** A repeated call earns an escalating reminder
  in the transcript and the model decides what to do about it.
- **A listener a command leaves behind is reported, not killed** — its process, pid and
  address, attributed by session, with a `kill` hint (Linux).
- `waive audit` prints every permission decision a session caused, subagents included;
  `--denied` narrows it to refusals.
- **The archive is not encrypted.** It mirrors conversations verbatim — after the
  redaction above — into a git repository you own; every sync scans for
  credential-shaped strings and warns, but never edits or blocks.

Worked examples: [permissions](examples/permissions/), [hooks](examples/hooks/),
[project-config](examples/project-config/).

## Command reference

```bash
waive run "add a --verbose flag and a test for it"
waive run --plan "how does compaction decide what to drop"
waive continue "and now write the changelog entry"
waive tui
waive scan --auto
waive models --all
waive check ramp/session/budget.py
waive undo --dry-run
waive usage --since 7d --by model
waive config --explain
```

The CLI is 25 top-level commands and 9 groups, 65 leaves in all. `waive --version` prints
the version.

| Command | What it does | Example |
|---|---|---|
| `waive run` | Run the agent on a task, headless | `waive run --json "fix the build"` |
| `waive tui` | Launch the interactive terminal UI | `waive tui --plan` |
| `waive continue` | Resume the most recent session | `waive continue "now add a test"` |
| `waive goal` | Work toward a goal across many turns | `waive goal "make CI green" --turns 20` |
| `waive review` | Review the current branch, read-only; print or post it | `waive review --base origin/main --post` |
| `waive fix-ci` | Fix a failing CI run from its log | `waive fix-ci --log test.log --until "pytest -q"` |
| `waive acp` | Speak the Agent Client Protocol on stdio, for an editor | Zed: `"agent_servers": {"waive": {"command": "waive", "args": ["acp"]}}` |
| `waive serve` | A long-lived Waive on a Unix socket (same protocol) | `waive serve --socket /tmp/ramp.sock` |
| `waive watch` | Run the agent whenever files change | `waive watch "src/**/*.py" --prompt "keep the docs in step"` |
| `waive check` | Run the static diagnostics the agent uses | `waive check ramp/agent/loop.py` |
| `waive init` | Write a project instruction file | `waive init --yes` |
| `waive setup` | Find the models here and assign the roles — run this first | `waive setup` |
| `waive doctor` | Check everything a first run depends on, and say what to do about each | `waive doctor` |
| `waive scan` | Find OpenAI-compatible servers on this network | `waive scan --auto --save`, `waive scan --prune` |
| `waive discover` | Probe one endpoint and list its models | `waive discover 192.0.2.10:8000` |
| `waive models` | List models and which role each one runs | `waive models --all` |
| `waive tools` | List the tools available to the agent | `waive tools` |
| `waive sessions` | List or search previous sessions | `waive sessions --search budget` |
| `waive checkpoints` | List checkpoints Waive has taken | `waive checkpoints --limit 5` |
| `waive undo` | Roll the tree back to a checkpoint | `waive undo --dry-run` |
| `waive audit` | Every permission decision a session caused | `waive audit --denied` |
| `waive usage` | Tokens and requests per model, day, session or role; `--delegations` counts delegate calls | `waive usage --since 7d --by role` |
| `waive friction` | What the harness refused, broke or dead-ended on | `waive friction --since 7d` |
| `waive profiles` | List the profiles that exist | `waive profiles` |
| `waive trust` | Allow a project's `.ramp.yaml` to act | `waive trust --show` |

<details>
<summary><b>Command groups</b> — model, config, providers, mcp, skills, plugins, memory, cron, archive</summary>

| Command | What it does |
|---|---|
| **`waive model`** | |
| `waive model` | Every model this machine can reach, and the role each one holds |
| `waive model set` | Make a model a role's primary, saved to the config |
| `waive model drop` | Remove a provider, and drop it from any role that pointed at it |
| `waive model scan` | Re-probe the network and assign the roles |
| **`waive config`** | |
| `waive config` | Show the effective configuration; `--explain` describes every setting |
| `waive config migrate` | Write an explicit `roles:` tree and remove the keys it supersedes |
| **`waive providers`** | |
| `waive providers list` | Every provider, with where its key comes from and never the key |
| `waive providers add` | Add a provider and probe it; a preset name is the whole command |
| `waive providers remove` | Remove a provider, and drop it from any role that pointed at it |
| **`waive mcp`** | |
| `waive mcp add` | Register a tool server: a command to run, or a URL to reach |
| `waive mcp list` | List registered servers and probe each one |
| `waive mcp login` | Authorize an `--oauth` HTTP server through its registration flow |
| `waive mcp logout` | Forget a server's OAuth grant |
| `waive mcp remove` | Unregister a server |
| **`waive skills`** | |
| `waive skills list` | List available skills, optionally filtered by task |
| `waive skills add` | Fetch a skill, scan it, show it, install it when you say so |
| `waive skills update` | Re-fetch installed skills and replace the changed ones |
| **`waive plugins`** | |
| `waive plugins add` | Fetch a plugin (skills, hooks, MCP servers), scan all of it, install when you say so |
| `waive plugins list` | Installed plugins and what each adds |
| `waive plugins update` | Fetch a plugin again; show the new findings before replacing it |
| `waive plugins disable` | Keep a plugin installed but load none of it |
| `waive plugins enable` | Load a disabled plugin again |
| `waive plugins remove` | Uninstall a plugin |
| `waive skills remove` | Remove a skill from the profile |
| `waive skills proposals` | Skill edits a session proposed, waiting for review |
| `waive skills review` | Show a proposal's diff and apply it |
| `waive skills discard` | Drop a proposal without applying it |
| **`waive memory`** | |
| `waive memory list` | Everything Waive carries into each conversation |
| `waive memory add` | Record a durable fact yourself |
| `waive memory forget` | Remove a remembered fact |
| `waive memory distill` | Ask the mechanical model what a finished session taught |
| **`waive cron`** | |
| `waive cron add` | Schedule a job; the prompt must be self-contained |
| `waive cron list` | List scheduled jobs |
| `waive cron run` | Run due jobs once, a specific job now, or poll continuously |
| `waive cron remove` | Remove a scheduled job |
| **`waive archive`** | |
| `waive archive init` | Set up the archive repository |
| `waive archive on` | Turn archiving on |
| `waive archive off` | Turn archiving off |
| `waive archive detail` | Choose how much of each conversation is kept |
| `waive archive sync` | Export pending conversations and commit them |
| `waive archive status` | Where the archive is, and what is waiting for it |
| `waive archive scan` | Look for credential-shaped strings in what is pending |

</details>

**`waive run` in scripts.** The prompt can come from stdin. `--json` streams one JSON
object per line and closes with a `summary` object; the exit code is `0` on success, `1`
on error, `2` on a usage mistake, `3` when the iteration limit was hit and `130` when it
was cancelled. `--quiet` prints only the answer, `--tools` narrows the toolsets,
`--reasoning` prints the model's thinking, `--until 'pytest -q'` retries until the
command exits 0 (`--attempts`, 5 by default), and `--extend` lets a long task earn more
iterations past the per-turn ceiling. `waive continue` resumes the newest session in the
current profile.

```bash
waive run --json "summarise this repo" | jq -c 'select(.type=="turn_complete")'
echo 'fix the failing tests' | waive run --until 'pytest -q'
```

<details open>
<summary><b>Inside the TUI</b></summary>

| Command | Usage | What it does |
|---|---|---|
| `/help` | `/help` | Show this list |
| `/model` | `/model [ref \| host[:port]]` | Scan, choose and assign models — everything in one screen |
| `/think` | `/think [off\|low\|hybrid\|high \| effort <level>]` | Show or change how the model thinks |
| `/effort` | `/effort [default\|low\|medium\|high]` | How hard the model thinks when it thinks |
| `/plan` | `/plan [off\|done]` | Toggle plan mode (investigate only) |
| `/steps` | `/steps [<n> [save]]` | How many steps one turn may take |
| `/mode` | `/mode [name]` | How much Waive may do without asking (shift+tab cycles) |
| `/approve` | `/approve [action [finding...]\|clear]` | Standing approvals for this session |
| `/undo` | `/undo [yes]` | Revert to the last checkpoint |
| `/diff` | `/diff` | Changes since the last checkpoint |
| `/memory` | `/memory [add\|forget]` | Show, add or forget facts |
| `/tools` | `/tools` | Tools by group, and what is withheld |
| `/skills` | `/skills [task]` | Skills, and what a task matches |
| `/compact` | `/compact` | Summarise history now |
| `/clear` | `/clear` | Start a fresh session (ctrl+l) |
| `/init` | `/init [notes] \| /init write` | Draft a project instruction file for this repo |
| `/tasks` | `/tasks [cancel <id ...\|all>]` | Background subagents and watches, and stopping them |
| `/bg` | `/bg` | Move the running command to the background (ctrl+b) |
| `/sessions` | `/sessions` | Recent sessions |
| `/archive` | `/archive [on\|off\|simple\|advanced]` | Mirror conversations to a git repo |
| `/search` | `/search [--here] <words>` | Find things said in earlier sessions |
| `/context` | `/context` | Where the context window is going |
| `/goal` | `/goal [--turns N] [--until CMD] <goal>` | Work toward a goal across many turns |
| `/reasoning` | `/reasoning` | The thinking behind the last answer |
| `/last` | `/last` | Reprint the last run of tool output in full |
| `/density` | `/density [compact\|normal\|airy\|auto]` | How much room the transcript gets |
| `/shell` | `/shell [commands\|processes]` | Every command this session ran, and what is still running |
| `/processes` | `/processes [log\|kill <id>]` | Background processes the agent started |

`/help` also answers to `?`, `/clear` to `/new`, and `/model` to `/models`.

**Keys:** shift+tab steps through the autonomy modes, `ctrl+u` undoes the last turn's
changes, `ctrl+r` shows its diff, `ctrl+p` toggles plan mode, `ctrl+z` suspends to the
shell and `ctrl+d` quits. `/help` lists them all.

**Esc stops** a running turn or goal loop at once — even before the model's first token —
and leaves whatever you had started typing in the prompt. With nothing running it clears
the prompt, as before; ctrl+c also stops a turn, and quits when nothing is running.

**The shell is yours too.** `ctrl+o` (or `/shell`) opens every command this session ran
— the agent's, its subagents' and yours, whole command and whole output — and a second
tab of everything still running: background servers with their ports and live logs, and
strays a command left behind, each one keypress from being killed. `ctrl+k` stops the
command the agent is waiting on without stopping the turn, and the model is told you did;
`ctrl+b` (or `/bg`, inside tmux) moves it to the background instead, still running, and the
agent can `watch` it and be told when it prints a line or exits — even after the turn ends.
`!cmd` runs a command yourself in the session's shell; the model reads its output with
your next prompt. While anything is running, the status bar says so (`1 running · :5173`).

</details>

Worked examples: [headless-and-json](examples/headless-and-json/),
[tui-basics](examples/tui-basics/), [plan-mode](examples/plan-mode/).

## Configuration

> [!NOTE]
> **Names on disk.** Waive was called ramp, and the names it reads and writes keep that
> name so existing installs and repositories keep working: the home directory
> `~/.ramp/` (or `$RAMP_HOME`), the `RAMP_*` environment variables, a project's
> `.ramp.yaml` and `.ramp/skills/`, a plugin's `ramp-plugin.yaml`, and the Python package
> `ramp` (`from ramp.sdk import Session`, `pip install 'ramp[browser]'`). The `ramp`
> command still works and is the same program as `waive`.

Layers, lowest first: defaults, `~/.ramp/config.yaml`, the active profile, a project
`.ramp.yaml`, CLI arguments, then `RAMP_*` environment variables, where `__` nests
(`RAMP_MODEL__REASONING=low`). `waive config` prints the effective result,
`waive config --explain` describes all 98 keys — they fall into 21 groups — and
`waive config --path` prints where the global file lives.

```yaml
model:
  roles:
    main: [lan/Qwen3.8-27B-NVFP4]
    mechanical: [lan/Qwen3.8-27B-NVFP4]
  reasoning: hybrid          # off | low | hybrid | high -- how often it thinks
  reasoning_effort: default  # how hard, when it does (subagents default to low)
  max_response_tokens: 0     # 0 derives it from the window
  retry_attempts: 3          # passes over the whole chain before giving up

permission:
  mode: dev                  # the config file says safe | dev | auto | plan
  rules:
    - action: write          # whole-file writes...
      path_pattern: "**/*.lock"
      policy: deny
    - action: edit           # ...and patches: two actions, so two rules
      path_pattern: "**/*.lock"
      policy: deny

archive:
  enabled: true
  detail: simple
```

**Project instructions.** Waive reads `AGENTS.md`, `CLAUDE.md`, `RAMP.md`,
`.cursorrules` and `.github/copilot-instructions.md` from the workspace root — every one
that exists — and each file's untracked `*.local.md` companion straight after it. A
file may take a share of the window (12,000 to 60,000 characters); anything cut is
reported on the session card and the headless session line, never dropped silently.

**Hooks** are commands Waive runs at nine points: `session_start`, `user_prompt`,
`pre_tool`, `post_tool`, `notification` (Waive is about to ask you something),
`subagent_stop`, `pre_compact`, `turn_complete` and `session_end`. Each gets a JSON
payload on stdin, with Claude Code's field names (`hook_event_name`, `tool_input`)
beside Waive's and `CLAUDE_PROJECT_DIR` in the environment. Exit 2 from `pre_tool`,
`user_prompt` or `turn_complete` blocks the thing about to happen, and what the hook
printed (or a JSON `reason`) becomes the reason the model is shown. A `pre_tool` hook
runs before the permission check and may print `{"decision": "allow" | "deny" | "ask"}`
and `{"updated_input": {...}}` (or Claude Code's `hookSpecificOutput`): `allow` skips
the question but never a protected path's refusal, `ask` asks even in `auto`, and a
rewritten call is what gets permission-checked. A `user_prompt` hook that prints
`{"context": "..."}` adds that text to the prompt. Hooks declared in a project
`.ramp.yaml` wait for `waive trust`. `compat.claude_hooks: user` also runs the hooks in
your `~/.claude/settings.json` (matchers like `Bash|Edit` map onto Waive's tools);
`user+project` adds a project's `.claude/settings*.json`, and only your own config can
say so.

**Telemetry** is a seam, not a service: `telemetry.sinks` takes `jsonl`, `log` and
`otlp` (which needs the `otel` extra), and empty means measured and discarded. Records carry numbers and names —
tokens, durations, model refs, tool names, and a failure's *kind* — never message text.
`waive usage` does not depend on it: it reads token counts from the session store.

**Web access** goes through a Sorted instance at `web.url`. The one configured out of the
box is a public service run by Waive's author — not on your machine — so `web_search`
works without an account, and the **first query asks** — in every mode but an
interactive `auto` session — naming the host, because a search query can name what you
are working on. "Always this" saves `web.consent: allow`; point `web.url`
at your own instance and nothing is asked. For a different engine, set
`web.enabled: false` and register a search MCP server instead.

**Plan mode** (`waive run --plan`, `waive tui --plan`, `/plan`) withholds every mutating
tool. The model investigates, writes a plan, and calls `exit_plan`; `--execute` then
runs it. `--auto`, `--safe` (the `manual` mode) or `--mode` alongside `--plan` imply
`--execute` and set what it may do while it does.

Worked examples: [providers](examples/providers/), [hooks](examples/hooks/),
[telemetry-and-usage](examples/telemetry-and-usage/), [mcp](examples/mcp/),
[plan-mode](examples/plan-mode/).

## Design choices

> [!NOTE]
> Most of Waive exists because a specific run went wrong. The budget module exists
> because one afternoon produced 273 context overflows in 52 minutes; `max_tokens` is
> derived from the window because 5,949 recorded tool calls showed what responses
> actually need. Each choice below was decided against something that happened.

<details>
<summary><b>Read the design choices</b> — the provider seam, actors, durability, budgets, routing, delegation, hooks, MCP, telemetry</summary>

**The provider seam is the byte stream.** Tests feed recorded SSE bytes through the
real parser; a fake that sits above it and yields ready-made chunks proves nothing. The
previous attempt at this spec shipped three parser bugs that way. *Evidence:*
`provider/stream.py`, `provider/wire/`, and the recorded traffic in
`tests/fixtures/native/`.

**Sessions are actors.** Each session is an asyncio task owning its state, taking
commands on one queue and publishing typed events on another, so there is no lock
anywhere in the module. The TUI and the headless renderer consume the same stream.
*Evidence:* `session/actor.py`, `session/events.py`.

**Durability precedes side effects.** A tool call is written to the session's inbox
before it runs, and on restart an interrupted call is reported rather than
re-executed. The spec said replay; the build said no, because the half-finished call is
most often a write, and a write that landed once and runs again is a second bug on top
of the crash. *Evidence:* `session/store.py`, `agent/loop.py`; the deviation is
recorded in [docs/CURRENT.md](docs/CURRENT.md).

**The system prompt is frozen after the first build.** Prompt caches key on a prefix,
so anything that varies per turn belongs in messages. The prompt carries a skill index
that never changes; bodies arrive through a tool call. *Evidence:* `context/prompt.py`,
`context/skills.py`.

**Ready before you type.** A session gets ready when it opens, not on your first prompt:
it waits for MCP servers, probes every provider, resolves the model, and reads the
project (workspace snapshot, repo map) at the same time as the model checks. Then, in an
interactive session on a local endpoint, it sends the system prompt and tool schemas once with a one-token reply
so the server caches that prefix (`agent.prewarm: auto | on | off`), and the first real
request prefills only your message. No prompt waits for that warm-up: one sent while it
runs cancels it and carries the prefix itself. A prompt waits at most 20 s for the rest,
then goes ahead without what is missing (the repo map, or the model checks, which the turn
repeats) and says which step was slow. The repo map stops after 5 s, never enters
`node_modules`, `.venv` or hidden folders, and runs on a thread a quit never waits for. A provider whose last probe found it healthy is
trusted at once and re-probed in the background. While the session sits idle it
re-checks every provider every `discovery.refresh_seconds` (300; `0` turns it off), says once when one stops or starts answering, and
re-warms the prefix. The status bar shows each stage ("checking models…"), and a prompt
you send flips it to working at once. *Evidence:* `agent/loop.py` (`warm_up`, `_get_ready`, `_prewarm`),
`cli/runtime.py` (`_keep_ready`), `provider/discovery.py` (`stale_ok`).

**Token counts are real.** `POST /tokenize` gives the count and `max_model_len` the
advertised window — but on a local box the advertised window is not the limit; the KV
cache is, shared by every request running at once. Waive reads it: vLLM reports it on
`/metrics` (`kv_cache_size_tokens`, or `num_gpu_blocks` × `block_size` on versions
without that label), llama.cpp its context pool on `/props` and `/slots`, SGLang
`max_total_num_tokens` on `/server_info` where present. The window is the advertised
one, or the pool divided among Waive's own requests that can land on that box — main,
the summariser, subagents — whichever is smaller, and the session says so when it is
smaller. A vLLM whose `/metrics` cannot be read still counts as holding one full
`max_model_len` request, because vLLM will not start otherwise. tensorfold's pool is
exactly its window, divided the same way. A model whose listing names no window, or that
the server does not list at all, is asked once: `/tokenize` first (vLLM and tensorfold
state `max_model_len` there), then a request for an impossible reply size, which servers
that check limits (vLLM, SGLang, TGI, most hosted APIs) refuse stating their window;
TGI's `/info` is read too. Any other local server that states a window but whose cache
cannot be read is held to 65,536, and the notice says why — "`/metrics` returned 404".
That was once the fixed cap for every local box: on one whose cache holds 2,129,742
tokens it spent a quarter of a 262,144 window and summarised a long turn every four
minutes. A server that states no window at all is assumed to have 8,192. `model.context_window_cap` is a hard cap if set, and a per-provider
`context_window` overrides both. Hosted endpoints are never capped. Where a number had
to be estimated the UI marks it with `~`. *Evidence:* `provider/discovery.py`
(`measure_kv_pool`), `provider/registry.py`.

**One place answers "does this fit?".** Every site that builds a request costs it in
one module, because the alternative was each site deciding for itself and most not
asking. *Evidence:* a live session logged 273 context overflows in 52 minutes —
61,537 prompt tokens plus 4,000 requested against a 65,536 window, one token over,
forever. `session/budget.py`.

**The tool schemas are counted, once, exactly.** They are part of every request and
were counted in none of them, so an 85 % threshold on a 65k endpoint was really firing
at about 90 %. Estimating overshot the real payload by 42 %, and that slack came out of
the conversation. *Evidence:* `session/budget.py`, `tool/schema.py`.

**A reply may use the room that is free.** Two numbers, not one. The *reserve* —
a quarter of the window, capped at 65,536 and at the model's own output limit — is what
compaction keeps free, so every reply can count on it. What a request *asks for* is
the room actually left: the window minus the prompt minus a margin (2 % for a measured
count, 5 % for an estimate), never below the reserve and never above 131,072;
`model.max_response_tokens`, when set, replaces all of this. Holding every reply to the reserve cut a thinking model off
at 16,384 tokens on a 65,536 window with three quarters of it empty. If a server still
refuses the size and its refusal says the prompt alone fits, Waive asks again for the
reserve before it compacts anything. A reply that is cut off before it makes a tool call
no longer ends the turn: the model is told it ran out of room and goes on in smaller
steps, twice at most. *Evidence:* across 5,949 recorded tool calls the largest
`write_file` carried 38,762 characters of arguments and the largest stored reasoning
86,066, and both come out of one completion budget. `session/budget.py`
(`response_room`), `agent/loop.py`.

**Retryable means retried, but failover comes first.** Trying the next endpoint costs
nothing; only when every endpoint has refused, and at least one refused for a reason
that might pass, does the chain back off and go round again. Nothing is retried once
output has been committed. *Evidence:* `provider/fallback.py`.

**Reasoning has two dials.** `model.reasoning` sets how often thinking happens through
`enable_thinking`; `model.reasoning_effort` sets how hard, and only works inside
`chat_template_kwargs`, because it is a template variable rather than a sampling
parameter. At temperature 0 with a fixed seed the levels are distinct: baseline 9,425
characters of reasoning, low 3,433, medium 5,284, high 9,216. An earlier measurement
sent it top-level, read the result through temperature noise, and concluded depth was
not controllable. `/think` and `/effort` change both live. *Evidence:*
`agent/reasoning.py`, `provider/request.py`, `provider/wire/base.py`.

**Routing is per role, not per process.** `main`, `subagent` and `mechanical` each name
an ordered list, and the first entry is that role's primary. Ranking `mechanical` onto
the smallest box because summarising is "small work" is backwards: its input is main's
transcript, so fitting main's window is a gate ahead of speed. *Evidence:*
`provider/registry.py`, `provider/assign.py`, `config/schema.py`.

**Scanning is staged, and never assigns a hosted provider.** The neighbour table is the
pre-scan: every entry answered an ARP request, so unlike a swept range there is no
question of whether anything is there. The prefix length is read, not assumed. Two
false positives are load-bearing: `{"data": []}` is truthy, and a 200 is not a promise
of JSON — a real host here answers `/v1/models` with HTML, and the `JSONDecodeError`
that raised killed the whole scan. *Evidence:* `provider/hosts.py`,
`provider/discovery.py`, `provider/assign.py`.

**Delegation isolates with worktrees, not locks.** Every file tool resolves through the
tool context's workdir and `terminal` spawns with that cwd, so pointing it at a worktree
is the isolation and no tool changed. Build artefacts are filtered out of the diff:
twice, a subagent imported a module to check its work, the `.pyc` joined the patch, and
`git apply` refused a good one-line edit along with it. *Evidence:* `agent/worktree.py`,
`agent/delegation.py`.

**A turn's tool calls run in waves.** Consecutive non-mutating calls overlap; a
mutating call waits for everything before it and runs alone. "Edit, then run the tests"
issued together used to start at once. *Evidence:* `agent/loop.py`.

**Loop hygiene advises; it never vetoes.** A repeated call earns an escalating reminder
injected as a stored message. Stopping the turn to ask a human blocks an autonomous run
and fires on the commonest correct workflow — edit, re-check, edit, re-check.
Bookkeeping tools are transparent to the chain, so a `todo` between two identical
searches cannot launder a loop. *Evidence:* `agent/doom_loop.py`.

**Approval prompts carry no attacker text.** Shell-risk findings are labels from a
closed enum, the child environment is an allowlist rather than `os.environ`, and
secrets files are unreadable by any tool in any mode. *Evidence:* `tool/shell_risk.py`,
`permission/findings.py`, `util/env.py`, `permission/protected.py`.

**Hooks are a contract, not a plugin API.** Nine events, JSON on stdin, exit 2 blocks
`pre_tool`, `user_prompt` and `turn_complete`, a `pre_tool` hook may decide or rewrite
the call before the permission check sees it, and a `user_prompt` hook may add context.
A project's hooks do not run until the directory is trusted. *Evidence:*
`tool/hooks.py`, `config/trust.py`.

**MCP servers are stdio or streamable HTTP,** with OAuth (RFC 9728 discovery, RFC 8414
metadata, RFC 7591 dynamic registration, RFC 8707 resource indicators, PKCE) and a
per-server trust setting that decides whether its tools may run unasked. Beyond tools,
Waive answers a server's own requests -- `roots/list` (the workspace), `ping`, and
`sampling/createMessage` (the mechanical model, as an `mcp_sampling` permission: AUTO
allows it, the other modes ask) -- follows `tools/list_changed` and `nextCursor`, and
exposes resources and prompts through the `mcp_resources` tool, which appears only when
a connected server offers either. *Evidence:* `mcp/client.py`, `mcp/oauth.py`,
`mcp/transport.py`, `tool/builtin/mcp_resources.py`.

**Telemetry records numbers and names, never text.** A span carries the model ref, the
tool name, token counts and durations, and a failed span records the *kind* of failure
— `Span.fail` records anything that is not a short label as `unlabelled`, so a
command's stderr or a server's message cannot ride along. The sink is a seam so the default can be nothing.
*Evidence:* `telemetry.py`.

</details>

[ARCH.md](ARCH.md) is the frozen spec, [docs/CURRENT.md](docs/CURRENT.md) records
every deviation from it and the known debt, and [docs/INVARIANTS.md](docs/INVARIANTS.md)
lists the rules each shipped bug left behind.

## Status

> [!IMPORTANT]
> **Measured here.** The daily drivers are LAN vLLM boxes — the primary a Qwen3.8-27B
> with a 262,144-token window — and a llama.cpp host. The scan timings above, the
> `max_tokens` study across 5,949 recorded tool calls, and the 273-overflow session are
> all from this hardware. The JSONL telemetry sink and `waive usage` run daily.

> [!WARNING]
> **Not yet verified.** The OTLP sink has never met a collector. MCP OAuth has only been
> run against a fake authorization server, and streamable-HTTP MCP was run once by hand
> against a FastMCP server on loopback; the suite uses a fake transport. The Anthropic,
> Gemini and Bedrock wires are proven on recorded traffic; the live tests for them need
> keys (`RAMP_TEST_ANTHROPIC_KEY`, `RAMP_TEST_GEMINI_KEY`, `RAMP_TEST_BEDROCK_MODEL`)
> and are opt-in. Python 3.13 is allowed by `requires-python` but CI runs 3.11 and 3.12.
>
> Also proven only against stand-ins so far: `waive acp` against a scripted ACP client,
> not a real editor; the container sandbox against a fake `docker`, and the Seatbelt
> profile by its text, never on a Mac; the LSP client against a fake language server;
> the GitHub Action by its command mapping, never on a GitHub runner; MCP sampling,
> roots and `list_changed` against a scripted server; and the reviewer model and
> best-of-N against recorded model replies; SGLang's `/server_info` and TGI's `/info`
> against recorded responses. bubblewrap and its network allowlist were run for real.
> There is no PyPI package — the name is taken — so installation is from this
> repository: `git clone` and `./scripts/install.sh`.

## Examples

Every directory under [examples/](examples/README.md) has a README, the files it needs,
and a test module that runs its commands. The command lines in a README are the strings
the tests execute, so a flag that changes fails the suite rather than rotting in prose.

| Directory | What it shows | Tags |
|---|---|---|
| [first-run](examples/first-run/) | Scanning a network and accepting the roles it proposes | getting-started, providers |
| [providers](examples/providers/) | Local and hosted providers, role chains, key references | providers |
| [headless-and-json](examples/headless-and-json/) | `waive run --json`, exit codes, images in a prompt | headless, automation, loops |
| [tui-basics](examples/tui-basics/) | The interactive UI and every slash command | tui |
| [permissions](examples/permissions/) | Modes, rules, approvals, checkpoints and undo | security, headless |
| [project-config](examples/project-config/) | `.ramp.yaml`, gated keys and `waive trust` | project, security |
| [hooks](examples/hooks/) | Five hooks: formatting, gating, context, notification | extensibility, automation |
| [skills](examples/skills/) | Writing a skill, installing one, reviewing proposals | extensibility, project |
| [memory-and-distill](examples/memory-and-distill/) | Durable facts and what a finished session taught | project, extensibility |
| [mcp](examples/mcp/) | A stdio server, an HTTP server, OAuth and trust | extensibility |
| [delegation](examples/delegation/) | Subagents in worktrees, and what comes back | multi-agent |
| [goal-loops](examples/goal-loops/) | `--until`, `--metric`, targets and plateaus | loops, headless, automation |
| [plan-mode](examples/plan-mode/) | Investigate, plan, then execute | security, headless |
| [browser](examples/browser/) | Driving a page by role and name | automation |
| [cron](examples/cron/) | Scheduled jobs and self-contained prompts | automation, headless |
| [archive](examples/archive/) | Mirroring conversations into a git repo | automation, security |
| [telemetry-and-usage](examples/telemetry-and-usage/) | Sinks, and reading the numbers back | observability |
| [harness-principles](examples/harness-principles/) | Spec-first work with a guard hook | extensibility, security |

## Sources and credits

Waive is an independent implementation, not a fork: its source was written here, against
[ARCH.md](ARCH.md), and what it took from the projects below is design — studied,
measured against this hardware, and rebuilt. Four things are carried over rather than
rebuilt, and each is labelled where it sits: the recorded provider traffic under
`tests/fixtures/native/` is byte-for-byte from opencode (MIT; its `SOURCE.txt` names
every file and the cassette it came from); the AWS SigV4 test vectors are from
awslabs/aws-c-auth; `ramp/file/documents.py` is adapted from Sorted's document
converter; and 31 of the 41 packaged skills are other people's work, shipped with
author, licence and source in each file's frontmatter. One prompt — the memory
distillation review — borrows its wording nearly verbatim from Hermes Agent's
`background_review.py`. Nothing else in the tree is copied, and a test checks that
every packaged skill without a `source:` line is one of Waive's own. Each upstream's
copyright and licence text travels with the package in
[`ramp/THIRD_PARTY_NOTICES.md`](ramp/THIRD_PARTY_NOTICES.md).

<!-- credits:begin -->

### Reference designs

Design was studied in these projects and rebuilt here; their code is not in Waive's source.
What is carried over as-is — skills, recorded traffic, test vectors — is listed in the two
sections below. Waive is not affiliated with or endorsed by any of these projects or their
owners, and their names are their owners' trademarks.

- [Hermes Agent](https://hermes-agent.nousresearch.com) (Nous Research, MIT, [github.com/NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)) — the narrow-waist tool set, skills, memory, cron, delegation and the prompt-cache discipline. Seven modules name the file they follow: the protected-path deny set in `ramp/permission/protected.py` after `agent/file_safety.py`; the child-process environment allowlist in `ramp/util/env.py` after `tools/env_passthrough.py`; the memory distillation wording in `ramp/agent/distill.py` after `agent/background_review.py`; the skill-guard pattern families in `ramp/context/skill_guard.py` after `tools/skills_guard.py`; the shell-risk classifier in `ramp/tool/shell_risk.py` after `tools/approval.py`; the archive redaction rules in `ramp/archive/redact.py` after `agent/redact.py`; and the skills-hub install sequence in `ramp/context/skill_install.py` after `tools/skills_hub_install.py`.
- [OpenCode](https://opencode.ai) (anomalyco, MIT, [github.com/anomalyco/opencode](https://github.com/anomalyco/opencode)) — route decomposition, durable sessions, doom-loop detection, the event-driven UI, wildcard permission rules, the output store (`ramp/file/output_store.py`), the Route/Protocol/Auth wire split (`ramp/provider/wire/`), the Gemini schema subset, the Bedrock cache-point placement (`ramp/provider/wire/bedrock.py`, after `bedrock-cache.ts`), the Anthropic cache-breakpoint placement (`ramp/provider/wire/anthropic.py`, with pi), the context-overflow pattern list (`ramp/error/classifier.py`, with pi) and the MCP registration body.
- Grok Build (xAI, Apache-2.0, [github.com/xai-org/grok-build](https://github.com/xai-org/grok-build)) — actor-isolated sessions, MCP-native tooling, two-pass compaction, optimistic file concurrency, persistent shell state, structured error kinds, and the `shell_access` / `exec_risk` / `security_findings` / `PermissionEvent` / trust designs (`ramp/tool/shell_risk.py`, `ramp/permission/findings.py`, `ramp/config/trust.py`).
- pi (MIT, [github.com/earendil-works/pi](https://github.com/earendil-works/pi)) — `--mode json` (`ramp/cli/jsonl.py`), Gemini signature handling, the thinking-model list, the retry max-delay rule, one-shot overflow recovery (`ramp/agent/loop.py`), and with opencode the Anthropic cache-breakpoint placement and the context-overflow pattern list.
- deepseek-harness (MIT, [github.com/deepseek-ai/deepseek-harness](https://github.com/deepseek-ai/deepseek-harness)) — the `$ENV:` / `$KEYRING:` credential references (`ramp/config/secrets.py`).
- Claude Code (Anthropic) — the hook contract in `ramp/tool/hooks.py` follows the shape Claude Code, Hermes Agent and pi converged on.

### Recorded traffic and test vectors

- **opencode recordings** — the 14 recorded response bodies under `tests/fixtures/native/` (the other files there are the matching requests and `SOURCE.txt`) are byte-for-byte from [`packages/llm/test/fixtures/recordings/`](https://github.com/anomalyco/opencode/tree/dev/packages/llm/test/fixtures/recordings) in opencode (MIT, Copyright (c) 2025 opencode), recorded 2026-04-28 by that project against the real Anthropic, Gemini and Bedrock APIs. `tests/fixtures/native/SOURCE.txt` names every file and the cassette and interaction it came from.
- **AWS SigV4 test vectors** — the credentials, timestamp and expected signatures in `tests/test_wire_bedrock.py` are from AWS's own signing suite, [`tests/aws-signing-test-suite/v4`](https://github.com/awslabs/aws-c-auth/tree/main/tests/aws-signing-test-suite/v4) in awslabs/aws-c-auth (Apache-2.0).
- **`ramp/file/documents.py`** — adapted from the document converter in [Sorted](https://waive.online/sorted), minus the half that renders HTML for a browser canvas. Sorted is by Waive's author, who contributes the converter under Waive's MIT licence.

### Skills in the box

<details>
<summary>41 packaged skills: who wrote each one, and where it came from</summary>

31 of the 41 packaged skills are other people's work; each file's frontmatter carries author, licence and source, and this table is checked against that frontmatter by the test suite. Every upstream repository below is MIT-licensed, confirmed against the GitHub API on 2026-09-09; each source cell links to the path the frontmatter names, at `main` where it still exists, and otherwise at a permalink to the last commit that had it: hermes-agent `4fcbe2d` for the five `skills/github/` entries that commit `c49fa88b` (2026-08-30) merged into `skills/software-development/github`, and mattpocock/skills `153fc1b` for `resolving-merge-conflicts`, which was removed upstream on 2026-09-24.

| Skill | Author | Source | Licence |
|---|---|---|---|
| `ast-grep` | Yeongyu Kim (code-yeongyu), adapted by Hermes Agent | [hermes-agent/optional-skills/software-development/ast-grep](https://github.com/NousResearch/hermes-agent/tree/main/optional-skills/software-development/ast-grep) | MIT |
| `code-wiki` | Teknium (teknium1), Hermes Agent | [hermes-agent/optional-skills/software-development/code-wiki](https://github.com/NousResearch/hermes-agent/tree/main/optional-skills/software-development/code-wiki) | MIT |
| `decision-brief` | Willard Moore | [hermes-agent/optional-skills/communication/one-three-one-rule](https://github.com/NousResearch/hermes-agent/tree/main/optional-skills/communication/one-three-one-rule) | MIT |
| `deploy-a-worker` | Hermes Agent | [hermes-agent/optional-skills/web-development/cloudflare-temporary-deploy](https://github.com/NousResearch/hermes-agent/tree/main/optional-skills/web-development/cloudflare-temporary-deploy) | MIT |
| `deprecation-and-migration` | Addy Osmani | [addyosmani/agent-skills/skills/deprecation-and-migration](https://github.com/addyosmani/agent-skills/tree/main/skills/deprecation-and-migration) | MIT |
| `diagnosing-bugs` | Matt Pocock | [mattpocock/skills/skills/engineering/diagnosing-bugs](https://github.com/mattpocock/skills/tree/main/skills/engineering/diagnosing-bugs) | MIT |
| `docker-management` | sprmn24 | [hermes-agent/optional-skills/devops/docker-management](https://github.com/NousResearch/hermes-agent/tree/main/optional-skills/devops/docker-management) | MIT |
| `domain-modeling` | Matt Pocock | [mattpocock/skills/skills/engineering/domain-modeling](https://github.com/mattpocock/skills/tree/main/skills/engineering/domain-modeling) | MIT |
| `github-auth` | Hermes Agent | [hermes-agent/skills/github/github-auth](https://github.com/NousResearch/hermes-agent/blob/4fcbe2d59c6b6daca8d64d67a7f71bb10dd89fa9/skills/github/github-auth/SKILL.md) | MIT |
| `github-code-review` | Hermes Agent | [hermes-agent/skills/github/github-code-review](https://github.com/NousResearch/hermes-agent/blob/4fcbe2d59c6b6daca8d64d67a7f71bb10dd89fa9/skills/github/github-code-review/SKILL.md) | MIT |
| `github-issue-to-pr` | Ben Barclay (benbarclay), Hermes Agent | [hermes-agent/skills/github/github-issue-to-pr](https://github.com/NousResearch/hermes-agent/blob/4fcbe2d59c6b6daca8d64d67a7f71bb10dd89fa9/skills/github/github-issue-to-pr/SKILL.md) | MIT |
| `github-issues` | Hermes Agent | [hermes-agent/skills/github/github-issues](https://github.com/NousResearch/hermes-agent/blob/4fcbe2d59c6b6daca8d64d67a7f71bb10dd89fa9/skills/github/github-issues/SKILL.md) | MIT |
| `github-pr-workflow` | Hermes Agent | [hermes-agent/skills/github/github-pr-workflow](https://github.com/NousResearch/hermes-agent/blob/4fcbe2d59c6b6daca8d64d67a7f71bb10dd89fa9/skills/github/github-pr-workflow/SKILL.md) | MIT |
| `grounded-citations` | Hermes Agent + Teknium | [hermes-agent/skills/research/grounded-citations](https://github.com/NousResearch/hermes-agent/tree/main/skills/research/grounded-citations) | MIT |
| `http-api-debugging` | eren-karakus0 | [hermes-agent/optional-skills/software-development/rest-graphql-debug](https://github.com/NousResearch/hermes-agent/tree/main/optional-skills/software-development/rest-graphql-debug) | MIT |
| `humanizer` | Siqi Chen (blader) | [blader/humanizer/SKILL.md](https://github.com/blader/humanizer/blob/main/SKILL.md) | MIT |
| `local-semantic-search` | Hermes Agent + Teknium | [hermes-agent/optional-skills/research/qmd](https://github.com/NousResearch/hermes-agent/tree/main/optional-skills/research/qmd) | MIT |
| `make-interfaces-feel-better` | Jakub Krehel | [jakubkrehel/make-interfaces-feel-better/skills/make-interfaces-feel-better](https://github.com/jakubkrehel/make-interfaces-feel-better/tree/main/skills/make-interfaces-feel-better) | MIT |
| `node-debugging` | Hermes Agent | [hermes-agent/skills/software-development/node-inspect-debugger](https://github.com/NousResearch/hermes-agent/tree/main/skills/software-development/node-inspect-debugger) | MIT |
| `performance-optimization` | Addy Osmani | [addyosmani/agent-skills/skills/performance-optimization](https://github.com/addyosmani/agent-skills/tree/main/skills/performance-optimization) | MIT |
| `python-debugpy` | Hermes Agent | [hermes-agent/skills/software-development/python-debugpy](https://github.com/NousResearch/hermes-agent/tree/main/skills/software-development/python-debugpy) | MIT |
| `requesting-code-review` | Hermes Agent (adapted from obra/superpowers + MorAlekss) | [hermes-agent/skills/software-development/requesting-code-review](https://github.com/NousResearch/hermes-agent/tree/main/skills/software-development/requesting-code-review) | MIT |
| `resolving-merge-conflicts` | Matt Pocock | [mattpocock/skills/skills/engineering/resolving-merge-conflicts](https://github.com/mattpocock/skills/tree/153fc1b93de6584562765cdce299324e1ff9e661/skills/engineering/resolving-merge-conflicts) | MIT |
| `secrets-with-1password` | arceus77-7, enhanced by Hermes Agent | [hermes-agent/optional-skills/security/1password](https://github.com/NousResearch/hermes-agent/tree/main/optional-skills/security/1password) | MIT |
| `security-and-hardening` | Addy Osmani | [addyosmani/agent-skills/skills/security-and-hardening](https://github.com/addyosmani/agent-skills/tree/main/skills/security-and-hardening) | MIT |
| `simplify-code` | Hermes Agent (inspired by Claude Code /simplify) | [hermes-agent/skills/software-development/simplify-code](https://github.com/NousResearch/hermes-agent/tree/main/skills/software-development/simplify-code) | MIT |
| `spike` | Hermes Agent (adapted from gsd-build/get-shit-done) | [hermes-agent/skills/software-development/spike](https://github.com/NousResearch/hermes-agent/tree/main/skills/software-development/spike) | MIT |
| `test-driven-development` | Hermes Agent (adapted from obra/superpowers) | [hermes-agent/skills/software-development/test-driven-development](https://github.com/NousResearch/hermes-agent/tree/main/skills/software-development/test-driven-development) | MIT |
| `to-tickets` | Matt Pocock | [mattpocock/skills/skills/engineering/to-tickets](https://github.com/mattpocock/skills/tree/main/skills/engineering/to-tickets) | MIT |
| `web-fetch` | FEUAZUR | [hermes-agent/optional-skills/research/scrapling](https://github.com/NousResearch/hermes-agent/tree/main/optional-skills/research/scrapling) | MIT |
| `web-search` | gamedevCloudy | [hermes-agent/optional-skills/research/duckduckgo-search](https://github.com/NousResearch/hermes-agent/tree/main/optional-skills/research/duckduckgo-search) | MIT |

</details>

The other 10 — `background-services`, `checking-deliverables`, `checkpoints-and-undo`, `delegating-work`, `external-side-effects`, `harness-principles`, `python-testing`, `recalling-past-work`, `structuring-commits`, `writing-skills` — are Waive's own.

### Dependencies and standards

- [Playwright](https://playwright.dev) runs the `browser` tool on its Chromium; the page is addressed through its aria snapshot.
- [git](https://git-scm.com) and [ripgrep](https://github.com/BurntSushi/ripgrep) are the non-Python requirements: git for checkpoints and worktrees, ripgrep for `search_files`.
- The [Model Context Protocol](https://modelcontextprotocol.io) specification, which originated at Anthropic, is what `waive mcp` speaks to external servers.
- [Sorted](https://waive.online/sorted) is the default `web_search` backend (`web.url`).
- The changelog follows [Keep a Changelog](https://keepachangelog.com), versions follow [Semantic Versioning](https://semver.org), and `CITATION.cff` follows the [Citation File Format](https://citation-file-format.github.io).
- Python dependencies, pinned exactly in `pyproject.toml`: httpx, pydantic, pydantic-settings, textual, rich, typer, shellingham, pyyaml, aiosqlite, aiofiles, croniter, python-dotenv, typing-extensions, jedi; playwright in the `browser` extra, keyring in `keyring`, and the OpenTelemetry SDK and OTLP exporter in `otel`.

`COMPARATIVE_ANALYSIS.md` records the research behind the borrowing, feature by feature, and `ARCH.md` credits each design principle to its source.

<!-- credits:end -->

## Development

```bash
./scripts/install.sh --dev
uv run pytest tests/                  # ~4,800 tests, hermetic, random order
uv run pytest tests/ -m "not live and not browser"  # skip Chromium too
uv run pytest -m live                 # the ones that need a real endpoint, opt-in
uv run ruff check ramp/ tests/ scripts/ evals/ examples/
uv run mypy ramp/
uv run python scripts/deadcode.py     # unreferenced symbols
uv run python scripts/duplication.py  # the same logic written twice
uv run python scripts/uncalled.py     # wired but never invoked
uv run python evals/run.py            # the agent task corpus, against a live model
uv run python evals/run.py --tasks-dir evals/scripted --only-dir --scripted   # no model
```

`evals/run.py` records Waive's version and commit, the endpoint behind each provider,
who served each request and a `--quant` label with every result. `--tasks-dir` adds
tasks written as `task.yaml` directories (`evals/external.py` documents the format), and
`python -m evals.adapters.terminal_bench SRC OUT` converts Terminal-Bench tasks into
that format. `--scripted` replays each task's recorded model, which is what CI runs.

The three gate scripts must stay clean; each answers a different question, and the
third exists because `RetryPolicy`, `Escalator` and `prune_inbox` all passed the first
two while doing nothing at all. `RAMP_TEST_ENDPOINT` points the live tests at your own
server.

`uv tool install --editable .` is a second environment: it resolves its own
dependencies, so a change to `pyproject.toml` leaves the `waive` on your PATH stale
while `uv run waive` is current. The installer's symlink into `~/.local/bin` avoids
that; `./scripts/install.sh --uninstall` also removes a `uv tool` install.

GitHub topics: agent, coding-agent, llm, local-first, vllm, llama-cpp,
openai-compatible, anthropic, gemini, bedrock, mcp, tui, textual, python, cli.

## Contributing, security, changelog

Contributions are welcome: read [CONTRIBUTING.md](CONTRIBUTING.md) first, and run the
gates above before opening a pull request. Security reports go through
[SECURITY.md](SECURITY.md), not the issue tracker. Releases and the reasoning behind
each change are in [CHANGELOG.md](CHANGELOG.md), which follows Keep a Changelog and
semantic versioning.

## Author and licence

Written by Nic Wienandt. MIT — see [LICENSE](LICENSE). If Waive is part of published
work, cite it with the metadata in [CITATION.cff](CITATION.cff); GitHub shows it under
"Cite this repository".
