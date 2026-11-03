# Examples

Worked, tested configurations of Waive: one directory per topic, each a README with
the commands to run and the files they need. Every command line and every
configuration block in these READMEs is executed or validated by `tests/examples/`,
so a README that drifts from the code fails the suite rather than the reader.

## How examples are tested

A README's fenced blocks carry a role in the info string after the language, and the
role decides what the tests do with the block. `bash run id=X` is checked against the
CLI's command tree and executed by the topic's test module -- the line the README
shows is the line that runs -- and its `text output id=X` or `json output id=X` block
is asserted against what the command printed. `bash doc reason=R` is checked against
the tree and not run; `R` says why (`network`, `interactive`, `long-running`,
`live-model`, `illustrative`), and a README may not have more `doc` blocks than
`run` blocks. `yaml file=home/config.yaml` must equal the shipped file byte for byte.
`yaml config` is a fragment validated against the config schema, every key of which
`waive config --explain` must describe. `yaml project` is a `.ramp.yaml`, validated both
trusted and untrusted. `yaml mcp` is an `mcp_servers.yaml` that must round-trip through
Waive's loader. `text tui` lists slash commands, each of which must exist. A block with
no role, two roles, an unknown attribute, or a `doc` without a reason fails with the
file and line.

Roles: `run`, `doc`, `file=`, `config`, `project`, `mcp`, `output`, `tui`.

The model is scripted in the tests -- recorded SSE bytes served through
`httpx.MockTransport`, below Waive's own parser -- so the suite is hermetic. Four of
the README lines are re-run against a live endpoint by `tests/examples/test_live.py`
when `RAMP_TEST_ENDPOINT` points at one: a plain `waive run`, the `--json` line from
`headless-and-json`, `until` from `goal-loops`, and `plan` from `plan-mode`.

## Conventions

- `home/` holds what goes under `~/.ramp`; `workspace/` holds what goes in the
  project. Copy them and go.
- `.ramp.yaml` and `.ramp/` ship under their real names. The repository's
  `.gitignore` excludes them everywhere else and re-admits them under `examples/`.
- Addresses are documentation addresses only: `192.0.2.x`, `198.51.100.x`,
  `203.0.113.x`, `127.0.0.1`, `*.invalid`, `localhost`. Never a private LAN address.
- Scripts an example ships -- hooks, MCP servers, benchmarks -- are POSIX `sh` or
  plain Python with no third-party dependency and no `import waive`. They are a user's
  files, and Waive's structural gates do not scan `examples/`.
- Each README opens with front matter (`title`, `tags`, `needs`, `tested-by`) and ends
  with "Verified by" naming the test functions that run it.

## Tags

| Tag | Covers |
|---|---|
| `getting-started` | the first run and the basics |
| `headless` | `waive run`, `--json`, piping |
| `tui` | the interactive interface |
| `providers` | endpoints, roles, fallbacks, hosted APIs |
| `security` | permissions, protected paths, trust, audit |
| `project` | `.ramp.yaml`, `waive init`, project skills |
| `automation` | goal loops, cron, watch, archive |
| `extensibility` | skills, hooks, MCP |
| `multi-agent` | delegation and worktrees |
| `loops` | `--until` and `--metric` |
| `observability` | telemetry, usage, logs |

`needs` is a subset of `git`, `chromium`, `live-model`, `none`.

## Index

<!-- index:begin -->
| Example | Tags | What it shows |
|---|---|---|
| [archive](archive/) | automation, security | Mirror conversations into a git repo you own, local until you push |
| [browser](browser/) | automation | Drive a real chromium: the accessibility tree is the address book |
| [cron](cron/) | automation, headless | Schedule a self-contained prompt, run what is due, deliver the answer |
| [delegation](delegation/) | multi-agent | Two subagents, two git worktrees, both diffs applied to your tree |
| [first-run](first-run/) | getting-started, providers | From an empty ~/.ramp to an answered prompt: scan, assign the three roles, run |
| [goal-loops](goal-loops/) | loops, headless, automation | Keep taking turns until a command passes or a measured number improves |
| [harness-principles](harness-principles/) | extensibility, security | Spec-first discipline with a hook that keeps the writer out of the checks |
| [headless-and-json](headless-and-json/) | headless, automation, loops | NDJSON on stdout, --until retrying against a real command, and an attached image |
| [hooks](hooks/) | extensibility, automation | Five scripts on five lifecycle events, one of which refuses a tool call |
| [mcp](mcp/) | extensibility | Register a stdio or HTTP MCP server and call its tools from a turn |
| [memory-and-distill](memory-and-distill/) | project, extensibility | What Waive carries between sessions, and what a finished session leaves behind |
| [permissions](permissions/) | security, headless | Modes, rules, protected paths, the audit trail, and undo after a scripted edit |
| [plan-mode](plan-mode/) | security, headless | Investigate without writing, then approve the plan with one flag |
| [project-config](project-config/) | project, security | What .ramp.yaml may do before waive trust, and what it may never do |
| [providers](providers/) | providers | Local endpoints, hosted wires, role chains, and keys referenced but never written |
| [skills](skills/) | extensibility, project | Install a skill from a path, and review the edit a session proposed |
| [telemetry-and-usage](telemetry-and-usage/) | observability | Spans and events to a JSONL file, and token totals per model |
| [tui-basics](tui-basics/) | tui | What the interactive interface adds: 25 slash commands over the same event stream |
<!-- index:end -->

`_template/` is the shape a new example starts from; it is exercised by the tests and
deliberately left out of the index.
