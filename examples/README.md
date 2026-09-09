# Examples

Worked, tested configurations of ramp: one directory per topic, each a README with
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
`ramp config --explain` must describe. `yaml project` is a `.ramp.yaml`, validated both
trusted and untrusted. `yaml mcp` is an `mcp_servers.yaml` that must round-trip through
ramp's loader. `text tui` lists slash commands, each of which must exist. A block with
no role, two roles, an unknown attribute, or a `doc` without a reason fails with the
file and line.

Roles: `run`, `doc`, `file=`, `config`, `project`, `mcp`, `output`, `tui`.

The model is scripted in the tests -- recorded SSE bytes served through
`httpx.MockTransport`, below ramp's own parser -- so the suite is hermetic. Four of
the README lines are re-run against a live endpoint by `tests/examples/test_live.py`
when `RAMP_TEST_ENDPOINT` points at one.

## Conventions

- `home/` holds what goes under `~/.ramp`; `workspace/` holds what goes in the
  project. Copy them and go.
- `.ramp.yaml` and `.ramp/` ship under their real names. The repository's
  `.gitignore` excludes them everywhere else and re-admits them under `examples/`.
- Addresses are documentation addresses only: `192.0.2.x`, `198.51.100.x`,
  `203.0.113.x`, `127.0.0.1`, `*.invalid`, `localhost`. Never a private LAN address.
- Scripts an example ships -- hooks, MCP servers, benchmarks -- are POSIX `sh` or
  plain Python with no third-party dependency and no `import ramp`. They are a user's
  files, and ramp's structural gates do not scan `examples/`.
- Each README opens with front matter (`title`, `tags`, `needs`, `tested-by`) and ends
  with "Verified by" naming the test functions that run it.

## Tags

| Tag | Covers |
|---|---|
| `getting-started` | the first run and the basics |
| `headless` | `ramp run`, `--json`, piping |
| `tui` | the interactive interface |
| `providers` | endpoints, roles, fallbacks, hosted APIs |
| `security` | permissions, protected paths, trust, audit |
| `project` | `.ramp.yaml`, `ramp init`, project skills |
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
<!-- index:end -->

`_template/` is the shape a new example starts from; it is exercised by the tests and
deliberately left out of the index.
