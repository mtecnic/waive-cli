# ramp

[![CI](https://github.com/mtecnic/ramp/actions/workflows/ci.yml/badge.svg)](https://github.com/mtecnic/ramp/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)](pyproject.toml)
[![Licence](https://img.shields.io/github/license/mtecnic/ramp)](LICENSE)

**Real Agents Maximizing Productivity** — a local-first agent harness for coding and
systems work.

<!-- Screenshot recipe, when one is added: build a RampApp under app.run_test() as
     tests/test_visibility.py does, call app.save_screenshot to an SVG under docs/, and
     read the SVG's text rows back in a test so a stale image fails rather than lies. -->

ramp runs an agent against models you host. Every local server speaks the
OpenAI-compatible API, so adding one is a URL; Anthropic, Gemini (and Vertex) and
Bedrock are spoken in their own dialects behind the same seam, and the tests feed each
wire the bytes the real API sent. It was built against a LAN of vLLM boxes — the
largest a Qwen3.8-27B with a 262,144-token window — and a llama.cpp host, and most of
what is in it is there because a specific run went wrong: the budget module exists
because one afternoon produced 273 context overflows in 52 minutes; `max_tokens` is
derived from the window because 5,949 recorded tool calls showed what responses
actually need. Hosted providers are one command away (`ramp providers add openrouter`),
but the harness is tuned for hardware you own.

## Quick start

```bash
./scripts/install.sh                      # builds .venv, puts `ramp` on your PATH
./scripts/install.sh --browser            # + chromium for the browser tool (~150 MB, once)

ramp scan --auto                          # find every server here, assign the roles
ramp run "add a --verbose flag and a test for it"
ramp run --json "summarise this repo" | jq -c 'select(.type=="turn_complete")'
ramp tui                                  # interactive
ramp providers add openrouter             # or openai, anthropic, gemini, deepseek, groq
```

The script installs uv if it is missing — asking first — syncs the environment from
`uv.lock`, and links `.venv/bin/ramp` into `~/.local/bin`. `--dev` adds the test
tooling and the chromium the browser tests drive, `--pip` skips uv entirely,
`--uninstall` reverses all of it.

`search_files` needs **ripgrep** on PATH; everything else is Python. The script checks
for it and prints the install command rather than failing, and ramp does the same at
the point of use: when something is missing — a package, a program, a shell command
that came back `command not found` — it names the install command that fixes *this*
environment, so the agent can act on it instead of guessing.

Worked examples: [first-run](examples/first-run/), [providers](examples/providers/).

## How a request flows

```mermaid
flowchart LR
  P["prompt<br/>ramp run · ramp tui · cron"] --> A["session actor<br/>session/actor.py"]
  A --> L["agent loop<br/>agent/loop.py"]
  L --> B["budget<br/>session/budget.py"]
  B --> C["role chain<br/>provider/fallback.py"]
  C --> E["endpoint + wire<br/>provider/endpoint.py · provider/wire/*"]
  E --> S["stream parser<br/>provider/stream.py · eventstream.py"]
  S --> V["events<br/>session/events.py"]
  V --> R1["TUI<br/>tui/app.py"]
  V --> R2["--json<br/>cli/jsonl.py"]
  V --> R3["headless<br/>cli/headless.py"]
  L --> T["tool call"]
  T --> PM["permission<br/>permission/manager.py"]
  PM --> H["hooks<br/>tool/hooks.py"]
  H --> I["durable inbox<br/>session/store.py"]
  I --> X["execute<br/>tool/registry.py"]
  X --> L
```

A prompt from `cli/main.py` reaches a session, and a session is an asyncio actor: it
owns its state, takes commands on one queue and publishes typed events on another.
There are no locks anywhere in `ramp/session/`. The loop asks `session/budget.py`
whether the request fits before it is built, picks the chain for the role, and streams
through the endpoint and the wire that dialect needs. The parser turns bytes into
events, and every renderer — the TUI, `--json`, the headless printer — consumes the
same event stream, so what you see in one you can parse in another.

A tool call takes the second leg: the registry resolves it, the permission manager
decides or asks, hooks may block it, the call is written to the durable inbox as
`executing`, and only then does it run. Interrupted calls are reported on restart, not
replayed.

Worked examples: [headless-and-json](examples/headless-and-json/),
[tui-basics](examples/tui-basics/).

## What it does

- **Edits code with 20 built-in tools.** `read_file`, `write_file`, `patch`,
  `search_files`, `list_dir`, `terminal`, `process`, `diagnostics`, `todo`, `memory`,
  `session_search`, `skill`, `skill_write`, `delegate`, `exit_plan`, `web_search`,
  `web_fetch`, `browser`, `code_intel`, `ask_user`. MCP servers add theirs on top,
  connected in the background so a slow server never delays the first turn.
  ([mcp](examples/mcp/))
- **Sees images.** `@shot.png` in a prompt becomes an image part at the send site, and
  `read_file` on a PNG or JPEG returns the picture rather than bytes. Vision turns
  disable thinking, because a reasoning model shown a screenshot spends its budget
  deliberating and returns nothing. ([headless-and-json](examples/headless-and-json/))
- **Finds the models on your network.** `ramp scan` reads the kernel's neighbour
  table, opens TCP connections to the hosts that answered, and asks only the survivors
  for `/v1/models`. ([first-run](examples/first-run/))
- **Drives a browser.** Playwright Chromium, addressed by role and name: the tool
  returns an aria snapshot — literally `button "Sign in"` — and the model clicks
  `role="button", name="Sign in"`. The snapshot is the address book, so nothing goes
  stale on a re-render. ([browser](examples/browser/))
- **Delegates into git worktrees.** A writing subagent gets a real worktree seeded
  from your *working* tree, untracked files included, and its diff is applied back.
  Two subagents told to edit one file get a refusal, never a merge.
  ([delegation](examples/delegation/))
- **Remembers across sessions.** Full-text search over every message, durable facts
  through `memory`, `ramp memory distill` to ask what a finished session taught, and an
  append-only JSONL archive in a git repo you own.
  ([memory-and-distill](examples/memory-and-distill/), [archive](examples/archive/))
- **Reads procedures instead of being told them.** 45 packaged skills, plus anything
  in `~/.claude/skills`, `~/.agents/skills`, `~/.openclaw/skills` and `.ramp/skills`.
  Only the index is in the system prompt; a body is fetched when a task matches it.
  `ramp skills add` fetches, scans, shows you the diff, and installs when you say so.
  ([skills](examples/skills/))
- **Is hard to lose work with.** A checkpoint is taken before the first mutation of a
  turn, `ramp undo` rolls the tree back to it, and the tool inbox is written before the
  side effect rather than after. ([permissions](examples/permissions/))
- **Counts context honestly.** `POST /tokenize` for the count and `max_model_len` for
  the window, both from the server; a `~` in the UI marks any number that was estimated
  instead. ([tui-basics](examples/tui-basics/))
- **Works toward a number.** `ramp goal --metric` runs your measurement after each turn
  and keeps the turn only when the number improved. ([goal-loops](examples/goal-loops/))
- **Runs unattended.** `ramp cron` for a schedule, `ramp watch` for file changes; both
  take prompts that must be self-contained, because nobody is there to answer a
  question. ([cron](examples/cron/))

## Providers, models and roles

```mermaid
flowchart TB
  subgraph config
    PR["providers[]: name · url · api · api_key"]
  end
  PR --> EP["Endpoint (transport)<br/>httpx, timeouts, stall detection, auth"]
  EP --> W{"api:"}
  W -->|"openai (default)<br/>vLLM · llama.cpp · OpenRouter · OpenAI"| WO["wire/openai.py"]
  W -->|anthropic| WA["wire/anthropic.py"]
  W -->|"gemini · vertex (auth: gcloud)"| WG["wire/gemini.py"]
  W -->|"bedrock (SigV4, region)"| WB["wire/bedrock.py"]
  WO & WA & WG & WB --> BYTES["bytes on the wire<br/>tests replay recorded SSE here"]
  BYTES --> EVT["one event type for every dialect"]
```

A provider is a name, a URL and an `api:`. `Endpoint` is transport — the client,
timeouts, the wait for first output, error classification — and the wire is dialect:
the URL it builds, the headers it signs, the body it sends, and how the response bytes
become events. Vertex takes `auth: gcloud` and uses the ADC credentials already on the
box; Bedrock signs with the AWS chain and needs a `region`. Keys may be written plain,
or as `$ENV:NAME`, or as `$KEYRING:service/user`; `ramp config` prints the reference and
never the value.

```mermaid
flowchart LR
  N["neighbour table<br/>hosts that exist"] --> T["TCP handshake<br/>kill dead ports"]
  T --> H["GET /v1/models<br/>survivors only"]
  H --> B["--auto: short completion<br/>per model, timed"]
  B --> R["propose roles<br/>main · subagent · mechanical"]
  R --> Y{"accept?"}
  Y -->|yes| C["write config"]
  Y -->|no| Z["write nothing"]
  H -. never .-> X["hosted providers<br/>excluded from assignment"]
```

Scanning is staged because probing every port over HTTP asks a question the TCP
handshake already answered. Measured over one /24 with 26 neighbours and 13 ports: 260
connect probes in 0.37 s, then 12 HTTP probes in 0.20 s. `--auto` adds one 16-token
completion per model to rank them. Roles are assigned lexicographically and the reasons
are printed: `main` takes the largest window, `subagent` prefers a box `main` is not on,
`mechanical` must still hold what `main` produces because its input is main's
transcript. Nothing is written until you accept it, and a hosted provider is never
assigned a role — a scan of your LAN should not silently start spending money.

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
serves before it is needed, so failover does not discover the name was wrong.

Worked examples: [providers](examples/providers/), [first-run](examples/first-run/).

## Working toward a number

```mermaid
flowchart TD
  S["checkpoint"] --> T["run a turn"]
  T --> M["run --metric CMD"]
  M --> Q{"strictly better?"}
  Q -->|yes| K["keep · new best · reset plateau"]
  Q -->|no| U["revert to best · plateau + 1"]
  K --> P{"target reached or<br/>plateau limit?"}
  U --> P
  P -->|no| T
  P -->|yes| E["stop, report best"]
```

```bash
ramp goal "make the failing tests pass" --until "pytest -q" --turns 12
ramp goal "shrink the p50" --metric "python bench.py" --minimize --target 120 --plateau 4
```

`--until CMD` makes the stopping condition objective: without it, ramp spends a turn of
its own asking the model whether the work is done, because a model asked to declare
itself finished mid-answer says "done" about unfinished work. `--metric CMD` reads a
number from stdout after every turn; a turn is kept only when it is strictly better,
and otherwise the tree is reverted to the best one seen. `--plateau K` stops after K
turns with no improvement. `/goal` does the same inside the TUI.

Worked example: [goal-loops](examples/goal-loops/).

## Safety

- **Four modes.** `safe` asks before anything that writes or runs, `dev` allows edits
  inside the workspace and asks for the rest, `auto` asks for almost nothing, and
  `plan` withholds every mutating tool so investigating stays possible.
- **Rules are `action` + `path_pattern` + `policy`,** matched in order, and a rule can
  allow or deny a whole class of calls without changing the mode.
- **A project `.ramp.yaml` may only lower the mode,** never raise it, and its
  executable keys — hooks, skill paths, providers, archive, the web URL — do nothing
  until `ramp trust` has been run in that directory. Cloning a repository must not be
  code execution.
- **Protected paths are denied to every tool in every mode.** Secrets files are never
  read or written by a tool, and the shell classifier honours the same registry, so
  `read_file .env` and `cat .env` give one answer. Only `permission.unprotect` lifts it.
- **Child processes get an allowlisted environment,** never `os.environ`. Harness-owned
  spawns (git, ripgrep) keep the full environment on purpose: their arguments are
  ramp's, not the model's.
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
- **A listener a command leaves behind is reported, not killed** — by process and
  session id, so you can decide.
- `ramp audit <SESSION>` prints every permission decision a session caused, subagents
  included.
- **The archive is not encrypted and not filtered.** It mirrors conversations verbatim
  into a git repository you own; `ramp archive scan` warns about credential-shaped
  strings but never edits or blocks.

Worked examples: [permissions](examples/permissions/), [hooks](examples/hooks/),
[project-config](examples/project-config/).

## Command reference

```bash
ramp run "add a --verbose flag and a test for it"
ramp run --plan "how does compaction decide what to drop"
ramp continue "and now write the changelog entry"
ramp tui
ramp scan --auto
ramp models --roles
ramp check ramp/session/budget.py
ramp undo --dry-run
ramp usage --since 7d --by model
ramp config --explain
```

The CLI is 19 top-level commands and 6 groups, 48 leaves in all.

| Command | What it does | Example |
|---|---|---|
| `ramp run` | Run the agent on a task, headless | `ramp run --json "fix the build"` |
| `ramp tui` | Launch the interactive terminal UI | `ramp tui --plan` |
| `ramp continue` | Resume the most recent session | `ramp continue "now add a test"` |
| `ramp goal` | Work toward a goal across many turns | `ramp goal "make CI green" --turns 20` |
| `ramp watch` | Run the agent whenever files change | `ramp watch "src/**/*.py" --prompt "keep the docs in step"` |
| `ramp check` | Run the static diagnostics the agent uses | `ramp check ramp/agent/loop.py` |
| `ramp init` | Write a project instruction file | `ramp init --yes` |
| `ramp scan` | Find OpenAI-compatible servers on this network | `ramp scan --auto --save` |
| `ramp discover` | Probe one endpoint and list its models | `ramp discover 192.0.2.10:8000` |
| `ramp models` | List models and which role each one runs | `ramp models --roles` |
| `ramp tools` | List the tools available to the agent | `ramp tools` |
| `ramp sessions` | List or search previous sessions | `ramp sessions --search budget` |
| `ramp checkpoints` | List checkpoints ramp has taken | `ramp checkpoints --limit 5` |
| `ramp undo` | Roll the tree back to a checkpoint | `ramp undo --dry-run` |
| `ramp audit` | Every permission decision a session caused | `ramp audit --denied` |
| `ramp usage` | Tokens and requests per model, day or session | `ramp usage --since 7d --by model` |
| `ramp config` | Show the effective configuration | `ramp config --explain` |
| `ramp profiles` | List the profiles that exist | `ramp profiles` |
| `ramp trust` | Allow a project's `.ramp.yaml` to act | `ramp trust --show` |

| Command | What it does |
|---|---|
| **`ramp providers`** | |
| `ramp providers list` | Every provider, with where its key comes from and never the key |
| `ramp providers add` | Add a provider and probe it; a preset name is the whole command |
| **`ramp mcp`** | |
| `ramp mcp add` | Register a tool server: a command to run, or a URL to reach |
| `ramp mcp list` | List registered servers and probe each one |
| `ramp mcp login` | Authorize an `--oauth` HTTP server through its registration flow |
| `ramp mcp logout` | Forget a server's OAuth grant |
| `ramp mcp remove` | Unregister a server |
| **`ramp skills`** | |
| `ramp skills list` | List available skills, optionally filtered by task |
| `ramp skills add` | Fetch a skill, scan it, show it, install it when you say so |
| `ramp skills update` | Re-fetch installed skills and replace the changed ones |
| `ramp skills remove` | Remove a skill from the profile |
| `ramp skills proposals` | Skill edits a session proposed, waiting for review |
| `ramp skills review` | Show a proposal's diff and apply it |
| `ramp skills discard` | Drop a proposal without applying it |
| **`ramp memory`** | |
| `ramp memory list` | Everything ramp carries into each conversation |
| `ramp memory add` | Record a durable fact yourself |
| `ramp memory forget` | Remove a remembered fact |
| `ramp memory distill` | Ask the mechanical model what a finished session taught |
| **`ramp cron`** | |
| `ramp cron add` | Schedule a job; the prompt must be self-contained |
| `ramp cron list` | List scheduled jobs |
| `ramp cron run` | Run due jobs once, a specific job now, or poll continuously |
| `ramp cron remove` | Remove a scheduled job |
| **`ramp archive`** | |
| `ramp archive init` | Set up the archive repository |
| `ramp archive on` | Turn archiving on |
| `ramp archive off` | Turn archiving off |
| `ramp archive detail` | Choose how much of each conversation is kept |
| `ramp archive sync` | Export pending conversations and commit them |
| `ramp archive status` | Where the archive is, and what is waiting for it |
| `ramp archive scan` | Look for credential-shaped strings in what is pending |

`ramp run --json` streams one JSON object per line and exits `0` on success, `1` on
error, `2` on a usage mistake, `3` when the iteration limit was hit and `130` when it
was cancelled.

Inside the TUI:

| Command | Usage | What it does |
|---|---|---|
| `/help` | `/help` | Show this list |
| `/model` | `/model [ref \| host[:port]]` | List models, switch, or borrow one from an address |
| `/models` | `/models` | Assign a model to each role |
| `/think` | `/think [off\|low\|hybrid\|high \| effort <level>]` | Show or change how the model thinks |
| `/effort` | `/effort [default\|low\|medium\|high]` | How hard the model thinks when it thinks |
| `/plan` | `/plan [off\|done]` | Toggle plan mode (investigate only) |
| `/mode` | `/mode [name]` | How much ramp may do without asking (shift+tab cycles) |
| `/approve` | `/approve [action [finding...]\|clear]` | Standing approvals for this session |
| `/undo` | `/undo [yes]` | Revert to the last checkpoint |
| `/diff` | `/diff` | Changes since the last checkpoint |
| `/memory` | `/memory [add\|forget]` | Show, add or forget facts |
| `/tools` | `/tools` | Tools by group, and what is withheld |
| `/skills` | `/skills [task]` | Skills, and what a task matches |
| `/compact` | `/compact` | Summarise history now |
| `/clear` | `/clear` | Start a fresh session (ctrl+l) |
| `/init` | `/init [notes] \| /init write` | Draft a project instruction file for this repo |
| `/sessions` | `/sessions` | Recent sessions |
| `/archive` | `/archive [on\|off\|simple\|advanced]` | Mirror conversations to a git repo |
| `/search` | `/search [--here] <words>` | Find things said in earlier sessions |
| `/context` | `/context` | Where the context window is going |
| `/goal` | `/goal [--turns N] [--until CMD] <goal>` | Work toward a goal across many turns |
| `/reasoning` | `/reasoning` | The thinking behind the last answer |
| `/last` | `/last` | Reprint the last run of tool output in full |
| `/density` | `/density [compact\|normal\|airy\|auto]` | How much room the transcript gets |
| `/processes` | `/processes [log\|kill <id>]` | Background processes the agent started |

`/help` also answers to `?`, and `/clear` to `/new`.

Worked examples: [headless-and-json](examples/headless-and-json/),
[tui-basics](examples/tui-basics/), [plan-mode](examples/plan-mode/).

## Configuration

Layers, lowest first: defaults, `~/.ramp/config.yaml`, the active profile, a project
`.ramp.yaml`, CLI arguments, then `RAMP_*` environment variables, where `__` nests
(`RAMP_MODEL__REASONING=low`). `ramp config --explain` describes all 77 keys — they
fall into 18 groups — and `ramp config --path` says which files were read.

```yaml
model:
  roles:
    main: [lan/Qwen3.8-27B-NVFP4]
    mechanical: [lan/Qwen3.8-27B-NVFP4]
  reasoning: hybrid          # off | low | hybrid | high -- how often it thinks
  reasoning_effort: default  # how hard, when it does
  max_response_tokens: 0     # 0 derives it from the window

permission:
  mode: dev
  rules:
    - action: write
      path_pattern: "**/*.lock"
      policy: deny

archive:
  enabled: true
  detail: simple
```

**Hooks** are commands ramp runs at seven points: `session_start`, `user_prompt`,
`pre_tool`, `post_tool`, `pre_compact`, `turn_complete` and `session_end`. Each gets a
JSON payload on stdin. Exit 2 blocks the thing that is about to happen — a tool call, a
prompt, the end of a turn — and stderr becomes the reason the model is shown; anything
a hook prints as `{"context": "..."}` on stdout is added to the conversation. Hooks
declared in a project `.ramp.yaml` wait for `ramp trust`.

**Telemetry** is a seam, not a service: `telemetry.sinks` takes `jsonl`, `log` and
`otlp`, empty means measured and discarded, and `ramp usage --since 7d --by model`
reads what was recorded. Records carry numbers and names — tokens, durations, model
refs, tool names — never message text.

**Web access** goes through a Sorted instance at `web.url`. For a different engine, set
`web.enabled: false` and register a search MCP server instead.

**Plan mode** (`ramp run --plan`, `ramp tui --plan`, `/plan`) withholds every mutating
tool. The model investigates, writes a plan, and calls `exit_plan`; `--execute` then
runs it, and `--auto` or `--safe` set what it may do while it does.

Worked examples: [providers](examples/providers/), [hooks](examples/hooks/),
[telemetry-and-usage](examples/telemetry-and-usage/), [mcp](examples/mcp/),
[plan-mode](examples/plan-mode/).

## Design choices

Each of these was decided against something that happened.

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

**Token counts are real.** `POST /tokenize` gives the count and `max_model_len` the
window; where a number had to be estimated the UI marks it with `~` rather than
presenting an estimate as a measurement. *Evidence:* `provider/endpoint.py`.

**One place answers "does this fit?".** Every site that builds a request costs it in
one module, because the alternative was each site deciding for itself and most not
asking. *Evidence:* a live session logged 273 context overflows in 52 minutes —
61,537 prompt tokens plus 4,000 requested against a 65,536 window, one token over,
forever. `session/budget.py`.

**The tool schemas are counted, once, exactly.** They are part of every request and
were counted in none of them, so an 85 % threshold on a 65k endpoint was really firing
at about 90 %. Estimating overshot the real payload by 42 %, and that slack came out of
the conversation. *Evidence:* `session/budget.py`, `tool/schema.py`.

**`max_tokens` is derived from the window.** A quarter of it, floored at 16,384 and
capped at 65,536, and the same number the budget reserves — an accounting that reserves
one figure while the request asks for another is fiction. *Evidence:* across 5,949
recorded tool calls the largest `write_file` carried 38,762 characters of arguments and
the largest stored reasoning 86,066, and both come out of one completion budget.
`session/budget.py`, `agent/loop.py`.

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
not controllable. *Evidence:* `provider/wire/openai.py`, `agent/reasoning.py`.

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

**Hooks are a contract, not a plugin API.** Seven events, JSON on stdin, exit 2 blocks
`pre_tool`, `user_prompt` and `turn_complete`, stdout may add context. A project's hooks
do not run until the directory is trusted. *Evidence:* `tool/hooks.py`,
`config/trust.py`.

**MCP servers are stdio or streamable HTTP,** with OAuth (RFC 9728 discovery, RFC 8414
metadata, RFC 7591 dynamic registration, RFC 8707 resource indicators, PKCE) and a
per-server trust setting that decides whether its tools may run unasked. *Evidence:*
`mcp/client.py`, `mcp/oauth.py`, `mcp/transport.py`.

**Telemetry records numbers and names, never text.** A span carries the model ref, the
tool name, token counts and durations; the sink is a seam so the default can be
nothing. *Evidence:* `telemetry.py`.

[ARCH.md](ARCH.md) is the frozen spec, [docs/CURRENT.md](docs/CURRENT.md) records every
deviation from it and the known debt, and [CLAUDE.md](CLAUDE.md) lists the invariants
that carry scar tissue.

## Status

**Measured here.** The daily drivers are LAN vLLM boxes — the primary a Qwen3.8-27B
with a 262,144-token window — and a llama.cpp host. The scan timings above, the
`max_tokens` study across 5,949 recorded tool calls, and the 273-overflow session are
all from this hardware. Streamable-HTTP MCP is exercised against a FastMCP server on
loopback. The JSONL telemetry sink and `ramp usage` run daily.

**Not yet verified.** The OTLP sink has never met a collector. MCP OAuth has only been
run against a fake authorization server. The Anthropic, Gemini and Bedrock wires are
proven on recorded traffic; the live tests for them need keys
(`RAMP_TEST_ANTHROPIC_KEY`, `RAMP_TEST_GEMINI_KEY`, `RAMP_TEST_BEDROCK_MODEL`) and are
opt-in. Python 3.13 is allowed by `requires-python` but CI runs 3.11 and 3.12. There is
no PyPI package — the name is taken — so installation is from this repository.

## Examples

Every directory under [examples/](examples/README.md) has a README, the files it needs,
and a test module that runs its commands. The command lines in a README are the strings
the tests execute, so a flag that changes fails the suite rather than rotting in prose.

| Directory | What it shows | Tags |
|---|---|---|
| [first-run](examples/first-run/) | Scanning a network and accepting the roles it proposes | getting-started, providers |
| [providers](examples/providers/) | Local and hosted providers, role chains, key references | providers |
| [headless-and-json](examples/headless-and-json/) | `ramp run --json`, exit codes, images in a prompt | headless |
| [tui-basics](examples/tui-basics/) | The interactive UI and every slash command | tui |
| [permissions](examples/permissions/) | Modes, rules, approvals, checkpoints and undo | security |
| [project-config](examples/project-config/) | `.ramp.yaml`, gated keys and `ramp trust` | project, security |
| [hooks](examples/hooks/) | Five hooks: formatting, gating, context, notification | extensibility, security |
| [skills](examples/skills/) | Writing a skill, installing one, reviewing proposals | extensibility |
| [memory-and-distill](examples/memory-and-distill/) | Durable facts and what a finished session taught | observability |
| [mcp](examples/mcp/) | A stdio server, an HTTP server, OAuth and trust | extensibility |
| [delegation](examples/delegation/) | Subagents in worktrees, and what comes back | multi-agent |
| [goal-loops](examples/goal-loops/) | `--until`, `--metric`, targets and plateaus | loops, automation |
| [plan-mode](examples/plan-mode/) | Investigate, plan, then execute | headless, security |
| [browser](examples/browser/) | Driving a page by role and name | extensibility |
| [cron](examples/cron/) | Scheduled jobs and self-contained prompts | automation |
| [archive](examples/archive/) | Mirroring conversations into a git repo | observability |
| [telemetry-and-usage](examples/telemetry-and-usage/) | Sinks, and reading the numbers back | observability |
| [harness-principles](examples/harness-principles/) | Spec-first work with a guard hook | project |

## Sources and credits

ramp is an independent implementation, not a fork: its source was written here, against
[ARCH.md](ARCH.md), and what it took from the projects below is design — studied,
measured against this hardware, and rebuilt. Four things are carried over rather than
rebuilt, and each is labelled where it sits: the recorded provider traffic under
`tests/fixtures/native/` is byte-for-byte from opencode (MIT; its `SOURCE.txt` names
every file and the cassette it came from); the AWS SigV4 test vectors are from
awslabs/aws-c-auth; `ramp/file/documents.py` is adapted from Sorted's document
converter; and 37 of the 45 packaged skills are other people's work, shipped with
author, licence and source in each file's frontmatter. One prompt — the memory
distillation review — borrows its wording nearly verbatim from Hermes Agent's
`background_review.py`. Nothing else in the tree is copied, and a test checks that
every packaged skill without a `source:` line is one of ramp's own.

<!-- credits:begin -->
<!-- credits:end -->

## Development

```bash
./scripts/install.sh --dev
uv run pytest tests/                  # ~3,200 tests, hermetic, random order
uv run pytest -m live                 # the ones that need a real endpoint, opt-in
uv run ruff check ramp/ tests/ scripts/ evals/ examples/
uv run mypy ramp/
uv run python scripts/deadcode.py     # unreferenced symbols
uv run python scripts/duplication.py  # the same logic written twice
uv run python scripts/uncalled.py     # wired but never invoked
uv run python evals/run.py            # the agent task corpus, against a live model
```

The three gate scripts must stay clean; each answers a different question, and the
third exists because `RetryPolicy`, `Escalator` and `prune_inbox` all passed the first
two while doing nothing at all.

`uv tool install --editable .` is a second environment: it resolves its own
dependencies, so a change to `pyproject.toml` leaves the `ramp` on your PATH stale
while `uv run ramp` is current. The installer's symlink into `~/.local/bin` avoids
that.

GitHub topics: agent, coding-agent, llm, local-first, vllm, llama-cpp,
openai-compatible, anthropic, gemini, bedrock, mcp, tui, textual, python, cli.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow and [CLAUDE.md](CLAUDE.md) for
the invariants a change must not undo.

## Contributing, security, changelog

Contributions are welcome: read [CONTRIBUTING.md](CONTRIBUTING.md) first, and run the
gates above before opening a pull request. Security reports go through
[SECURITY.md](SECURITY.md), not the issue tracker. Releases and the reasoning behind
each change are in [CHANGELOG.md](CHANGELOG.md), which follows Keep a Changelog and
semantic versioning.

## Author and licence

Written by Nic Wienandt. MIT — see [LICENSE](LICENSE). If ramp is part of published
work, cite it with the metadata in [CITATION.cff](CITATION.cff); GitHub shows it under
"Cite this repository".
