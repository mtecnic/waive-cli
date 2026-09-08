# ramp

[![CI](https://github.com/mtecnic/ramp/actions/workflows/ci.yml/badge.svg)](https://github.com/mtecnic/ramp/actions/workflows/ci.yml)

**Real Agents Maximizing Productivity** — a local-first agent harness for coding and
systems work. Every local server speaks the OpenAI-compatible API, so adding one is a
URL; Anthropic, Gemini (and Vertex) and Bedrock are spoken in their own dialects behind
the same seam.

```bash
./scripts/install.sh                      # builds .venv, puts `ramp` on your PATH
./scripts/install.sh --browser            # + chromium for the browser tool (~150 MB, once)

ramp scan --auto                          # find every server here, assign the roles
ramp run "add a --verbose flag and a test for it"
ramp run --json "…" | jq -c 'select(.type=="turn_complete")'   # machine-readable events
ramp tui                                  # interactive
```

The script installs uv if it is missing — asking first — syncs the environment from
`uv.lock`, and links `.venv/bin/ramp` into `~/.local/bin`. `--dev` adds the test
tooling and the chromium the browser tests drive, `--pip` skips uv entirely, `--uninstall` reverses all of it. Doing it by hand
is `uv tool install --editable .`, which is a second environment and carries the
staleness trap described under [Development](#development).

`search_files` needs **ripgrep** on PATH; everything else is Python. The script checks
for it and prints the install command rather than failing, and ramp does the same at
the point of use: when something is missing — a package, a program, a shell command
that came back `command not found` — it says which install command fixes *this*
environment, so the agent can act on it instead of guessing.

## Acknowledgements

ramp is an independent implementation, not a fork: no code was copied from any of
these projects. What it took was ideas — studied, adapted, and rebuilt for a
local-first, fleet-first use case.

- [Hermes Agent](https://hermes-agent.nousresearch.com) (Nous Research) — the
  narrow-waist tool model, skills, memory, cron, delegation, and the
  prompt-cache-as-invariant discipline.
- [OpenCode](https://opencode.ai) (anomalyco, MIT) — route decomposition, the
  durable-session model, and optimistic file concurrency.
- [Grok Build](https://x.ai) (xAI) — the actor-isolated session design and
  MCP-native tooling.
- [Model Context Protocol](https://modelcontextprotocol.io) (Anthropic) — the
  standard ramp speaks for external tools via its MCP client.
- [Playwright](https://playwright.dev) — the browser tool runs on its Chromium.

`COMPARATIVE_ANALYSIS.md` records the research behind the borrowing, feature by
feature, and `ARCH.md` credits each design principle to its source.

## What it does

**Writes code, and checks its own work.** 18 built-in tools: `read_file`, `write_file`,
`patch` (single or batched edits), `search_files`, `list_dir`, `terminal` (foreground
and background), `process`, `diagnostics`, `todo`, `memory`, `session_search`, `skill`,
`skill_write`, `delegate`, `exit_plan`, `web_search`, `web_fetch`, `browser` (including
key-press and console capture). Plus any MCP server you point it at — connected in the
background, so a slow or dead server never delays startup.

**Sees.** Reference an image with `@screenshot.png` and it goes to the model as an
image, not a filename — and the agent can look at images it produced or found itself:
`read_file` on a PNG/JPEG attaches the picture instead of refusing a binary. "Why does
this look wrong" is answerable in both directions.

**Finds your models and places them.** `ramp scan` reads the kernel's neighbour table
for hosts that are known to exist, eliminates dead ports with a TCP handshake, and asks
only the survivors for `/v1/models` — a whole /24 in well under a second. `--auto` then
times a short completion on each model and proposes a role for every one: the largest
context window runs the conversation, a *different* box runs subagents so delegation is
actually parallel, and the rest handles compaction. It shows you why, and writes nothing
until you accept. Every role keeps its own ordered fallbacks.

**Drives a browser.** `browser` holds a real headless Chromium open across tool calls,
so logins and multi-step flows work. Pages come back as an accessibility tree, and the
model clicks what it can see, by role and name. Screenshots come back as images it can
actually look at.

**Delegates work that writes.** `delegate(write=true)` gives each subagent its own git
worktree, seeded from your *working* tree rather than HEAD, and applies its diff back
when it finishes. Two subagents on separate files both land; two on the same file get a
clean refusal rather than a merge.

**Remembers.** Every conversation is searchable (`ramp sessions --search`, `/search`,
or the agent's own `session_search`). `ramp archive` mirrors them all into a git repo
you control — JSONL, one file per session, optionally pushed to a private remote.

**Reads procedures.** 30 packaged skills, plus anything in `~/.claude/skills`,
`~/.agents/skills`, `~/.openclaw/skills` or your own `.ramp/skills`. An index sits in the prompt; the full
text is fetched only when it is needed.

**Is hard to lose work with.** Git checkpoints before the first mutating action of a
turn, so `ramp undo` reverts any turn. Tool calls are recorded *before* they execute,
so an interrupted call is found and reported on restart rather than silently replayed.

**Counts context honestly.** Token counts come from the server's `/tokenize` and the
model's real `max_model_len`, never a character estimate. The UI marks anything it had
to guess.

## Commands

```bash
ramp run "..."          # headless, one task
ramp tui                # interactive
ramp goal "..."         # keep going until a condition holds
ramp goal "..." --metric CMD --minimize   # keep only the turns that improve the number
ramp continue           # resume the last session

ramp scan [--deep] [--auto]  # find servers, rank them, assign roles
ramp discover HOST:PORT      # probe one endpoint
ramp providers add openrouter    # or openai, anthropic, gemini, deepseek, groq, mistral, together, --url
ramp models | tools | skills | sessions | config | profiles

ramp undo               # revert the last turn   ramp checkpoints
ramp init               # write an AGENTS.md for this project
ramp check              # environment self-test
ramp watch              # act on file changes as they happen
ramp memory list|add|forget                      # durable facts
ramp archive init|on|off|sync|status|detail|scan # conversation mirror
ramp cron add NAME "PROMPT" -s daily             # scheduled runs
ramp mcp add NAME COMMAND [ARGS...]              # MCP servers (stdio)
ramp mcp add NAME --url URL [--oauth]            # … over streamable HTTP; `ramp mcp login NAME`
ramp usage --since 7d --by model                 # tokens and requests per model, day or session
ramp skills add owner/repo/skills/name           # fetch, scan, show, confirm; remove | update
ramp memory distill [--dry-run]                  # what the last session taught, into memory
ramp skills proposals | review NAME | discard     # skill edits a session proposed
```

## Configuration

`~/.ramp/config.yaml`, overridden by `.ramp.yaml` in a project, overridden by `RAMP_*`
environment variables (`RAMP_AGENT__MAX_ITERATIONS=10` sets `agent.max_iterations`).
`ramp config --explain` describes every setting.

```yaml
model:
  roles:               # first is the primary, the rest are that role's fallbacks
    main:       [lan/Qwen3.8-27B-NVFP4, lan39/Qwen3.8-27B-AWQ-INT4]
    subagent:   [lan39/Qwen3.8-27B-AWQ-INT4, lan2/Qwen3.8-27B-NVFP4]
    mechanical: [lan2/Qwen3.8-27B-NVFP4]
providers:
  - name: lan
    url: http://192.0.2.10:8000
  - name: openrouter         # `ramp providers add openrouter` writes this, key from the env
    url: https://openrouter.ai/api
    api_key: $ENV:OPENROUTER_API_KEY
  - name: anthropic          # hosted providers speak their own dialect; `api` selects it
    url: https://api.anthropic.com
    api: anthropic
    api_key: $ENV:ANTHROPIC_API_KEY
  - name: gemini
    url: https://generativelanguage.googleapis.com
    api: gemini
    api_key: $ENV:GEMINI_API_KEY
  - name: vertex             # the same wire; your own `gcloud auth application-default login`
    url: https://us-central1-aiplatform.googleapis.com/v1/projects/PROJECT/locations/us-central1/publishers/google
    api: gemini
    auth: gcloud
  - name: bedrock            # AWS_BEARER_TOKEN_BEDROCK, the key variables, or a profile
    url: https://bedrock-runtime.us-east-1.amazonaws.com
    api: bedrock
    region: us-east-1
permission:
  mode: dev            # safe = ask before editing | dev = auto-edit, ask before shell | auto = no prompts
  rules:
    - action: edit
      path_pattern: "**/.env*"
      policy: deny
archive:
  enabled: false       # mirror conversations to a git repo
  detail: advanced     # simple = the conversation | advanced = + reasoning, tool calls
```

Skills are markdown procedures the model reads on demand; 45 ship in the box (ported
from hermes-agent, addyosmani/agent-skills, mattpocock/skills, humanizer, loopy and
others, with provenance in each file), and `ramp skills add owner/repo[/path]` fetches
more: scanned for injection patterns and secrets, shown, installed only when you say
so. A starter stack from the community lists, all one command each:
`ramp skills add Panniantong/Agent-Reach` (public sites without API keys),
`ramp skills add ZeroPointRepo/youtube-skills`, `ramp skills add kepano/defuddle`,
`ramp skills add mukul975/Anthropic-Cybersecurity-Skills --name <skill>` (818 skills;
pick), `ramp skills add addyosmani/agent-skills --all` for the rest of that pack.

Hooks run your own commands on the agent's lifecycle:

```yaml
hooks:
  - event: post_tool          # session_start | user_prompt | pre_tool | post_tool |
    tools: [patch, write_file]  # pre_compact | turn_complete | session_end
    command: "ruff format {path}"
  - event: turn_complete      # exit 2 sends the model back with the reason
    command: "uv run pytest -q || { echo 'tests fail; keep going' >&2; exit 2; }"
```

The event's JSON arrives on stdin; exit 2 blocks a call, a prompt, or stopping; stdout
JSON `{"context": ...}` is shown to the model. Hooks from a project's `.ramp.yaml` run
only after `ramp trust`.

Telemetry is off until a sink is named: `telemetry.sinks: [jsonl]` writes every provider
request, tool call and turn as a span and every completion as a `usage` event to
`~/.ramp/telemetry.jsonl`; `otlp` sends them to a collector (`pip install ramp[otel]`,
`telemetry.otlp_endpoint`). Records carry numbers and names, never arguments or text.
`logging.format: json` makes the log one redacted object per line.

`ramp run --json` writes one JSON object per line to stdout (`session`, `turn_start`,
`tool_call`, `tool_result`, `text_delta`, `turn_complete`, `summary`, …) and keeps every
human line on stderr. The closing `summary` names the outcome and its exit code: `ok`
0, `error` 1, usage 2, `iteration_limit` 3, `cancelled` 130.

`web_search` and `web_fetch` go through Sorted, the search backend ramp ships
configured for. `web.url` accepts any Sorted instance; to use another engine, set
`web.enabled: false` and add a search MCP server with `ramp mcp add`.

Plan mode (`ramp run --plan`, or ctrl+p in the TUI) withholds every mutating tool, so
the agent can investigate a change it cannot make. When its plan is ready it calls
`exit_plan`: the TUI shows the plan for approval — into the mode you came from, AUTO,
or MANUAL, or keep planning. Approval seeds the task list from the plan's checkboxes,
writes PLAN.md, takes a checkpoint, and the plan rides every request until the list is
done. Headless, `ramp run --plan` prints the plan; add `--execute` (or `--auto`/
`--safe`) to approve it and carry it out in one run.

**A note on the archive:** it is not encrypted and it is not filtered. It holds whatever
the agent saw — files it read, terminal output, anything you pasted. `ramp archive scan`
looks for credential-shaped strings and warns, but that is a pattern match, not a
guarantee. Keep the remote private.

## Development

```bash
./scripts/install.sh --dev                # the venv the tests run in, chromium, and `ramp` on PATH

uv run pytest tests/          # ~2,100 tests, hermetic, random order
uv run pytest -m live         # against a real endpoint
uv run ruff check ramp/ tests/ scripts/ evals/
uv run mypy ramp/
uv run python scripts/deadcode.py     # unreferenced symbols — must stay clean
uv run python scripts/duplication.py  # same logic twice — must stay clean
uv run python scripts/uncalled.py     # wired but never invoked — must stay clean
uv run python evals/run.py    # agent task corpus against a live model
```

**If you installed `ramp` as a tool and then changed a dependency, reinstall it:**

```bash
uv tool install --force --editable .
```

An editable tool install picks up code changes immediately and dependency changes never
— its dependency set is fixed when it is installed, and `uv sync` in the source tree
populates the development venv, not the tool environment. That gap cost a real debugging
session: `ramp browser` ran new code against an old dependency list and reported a
missing playwright that was, by then, installed in two other interpreters. Tools now say
which command fixes *their* environment, but the reinstall is still yours to run.

`scripts/install.sh` sidesteps that gap rather than papering over it: the `ramp` on your
PATH is a symlink to `.venv/bin/ramp`, so the environment the command runs in *is* the
one `uv sync` maintains, and a dependency change needs no second step. Re-running the
script is still how you apply one — and note that it syncs, so a run without `--dev`
removes the dev extra a previous run with it installed.

Supports Python 3.11–3.13. Worth running the suite on 3.11 as well as your default —
asyncio's subprocess behaviour differs, and a bug has hidden in that gap before.

See `ARCH.md` for the architecture, `COMPARATIVE_ANALYSIS.md` for the research behind
it, and `CLAUDE.md` for the invariants worth not breaking.

---

MIT licensed — see [LICENSE](LICENSE).

## Contributing

See `CONTRIBUTING.md` for the setup, the gates every change must pass, and how tests
are written here; `SECURITY.md` for how to report a vulnerability; `CHANGELOG.md` for
what changed when.

## Author and licence

ramp is written by Nic Wienandt ([mtecnic](https://github.com/mtecnic)) and released
under the MIT licence; see `LICENSE`. If ramp is part of published work, cite it with
the metadata in `CITATION.cff` (GitHub shows it under "Cite this repository").
