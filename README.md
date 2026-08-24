# ramp

**Real Agents Maximizing Productivity** — a local-first agent harness for coding and
systems work. Everything speaks the OpenAI-compatible API, so a local vLLM box and a
hosted provider travel the same code path, and adding a provider is a URL.

```bash
uv tool install --editable .              # puts `ramp` on your PATH
uv run playwright install chromium        # for the browser tool (~150 MB, once)

ramp scan --auto                          # find every server here, assign the roles
ramp run "add a --verbose flag and a test for it"
ramp tui                                  # interactive
```

`search_files` needs **ripgrep** on PATH; everything else is Python. When something is
missing — a package, a program, a shell command that came back `command not found` —
ramp says which install command fixes *this* environment, so the agent can act on it
instead of guessing.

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

**Writes code, and checks its own work.** 17 built-in tools: `read_file`, `write_file`,
`patch`, `search_files`, `list_dir`, `terminal` (foreground and background), `process`,
`diagnostics`, `todo`, `memory`, `session_search`, `skill`, `skill_write`, `delegate`,
`web_search`, `web_fetch`, `browser`. Plus any MCP server you point it at.

**Sees.** Reference an image with `@screenshot.png` and it goes to the model as an
image, not a filename — so "why does this look wrong" is answerable.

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
`~/.agents/skills` or your own `.ramp/skills`. An index sits in the prompt; the full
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
ramp continue           # resume the last session

ramp scan [--deep] [--auto]  # find servers, rank them, assign roles
ramp discover HOST:PORT      # probe one endpoint
ramp models | tools | skills | sessions | config | profiles

ramp undo               # revert the last turn   ramp checkpoints
ramp archive on|sync|status|scan                 # conversation mirror
ramp cron add NAME "PROMPT" -s daily             # scheduled runs
ramp mcp add NAME COMMAND [ARGS...]              # MCP servers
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
    url: http://192.168.86.24:8000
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

Plan mode (`ramp run --plan`, or ctrl+p in the TUI) withholds every mutating tool, so
the agent can investigate a change it cannot make.

**A note on the archive:** it is not encrypted and it is not filtered. It holds whatever
the agent saw — files it read, terminal output, anything you pasted. `ramp archive scan`
looks for credential-shaped strings and warns, but that is a pattern match, not a
guarantee. Keep the remote private.

## Development

```bash
uv venv && uv pip install -e ".[dev]"     # the venv the tests run in

uv run pytest tests/          # 1838 tests, hermetic, random order
uv run pytest -m live         # against a real endpoint
uv run ruff check ramp/ tests/ scripts/ evals/
uv run mypy ramp/
uv run python scripts/deadcode.py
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

Supports Python 3.11–3.13. Worth running the suite on 3.11 as well as your default —
asyncio's subprocess behaviour differs, and a bug has hidden in that gap before.

See `ARCH.md` for the architecture, `COMPARATIVE_ANALYSIS.md` for the research behind
it, and `CLAUDE.md` for the invariants worth not breaking.

---

MIT licensed — see [LICENSE](LICENSE).
