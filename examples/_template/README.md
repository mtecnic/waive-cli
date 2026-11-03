---
title: Template
tags: [getting-started]
needs: [none]
tested-by: tests/examples/test_corpus.py
---
# Template

## What

The shape every example follows, with one fenced block of every role the test
harness recognises. It is not listed in the index; `tests/examples/test_corpus.py`
uses it to prove each guard and each helper on something small. Copy the directory
to start a new example, then replace every block.

## Files

- [home/config.yaml](home/config.yaml) -- what goes under `~/.ramp`
- [workspace/.ramp.yaml](workspace/.ramp.yaml) -- project config under its real name;
  its `hooks` key loads only after `waive trust .`
- [workspace/.ramp/hooks/template-hook.sh](workspace/.ramp/hooks/template-hook.sh) --
  a `pre_tool` hook that refuses writes under `secret/`
- [workspace/template-skill/SKILL.md](workspace/template-skill/SKILL.md) -- a skill
- [workspace/template_server.py](workspace/template_server.py) -- a stdio MCP server
  with one tool, `echo`

## Run

The `run` blocks below are executed by the test module named in the front matter,
through the CLI, with a scripted model. The line the README shows is the line that runs.

```bash run id=hello
waive run --quiet "say hello"
```

```text output id=hello
hello from the template
```

`waive config` prints the effective configuration. Run inside `workspace/`, the
project's `agent.max_iterations: 12` overrides the home's 20; the project's hook is
absent from the output because the directory has not been trusted yet.

```bash run id=config
waive config
```

```text output id=config
profile: default
…
max_iterations: 12
```

With `--json`, stdout is one JSON object per line and everything human goes to
stderr. The expected block names only the fields it checks; the real lines carry more.

```bash run id=json
waive run --json "say hello"
```

```json output id=json
{"type": "session", "plan": false}
{"type": "summary", "outcome": "ok", "exit_code": 0}
```

## What to expect

The home configuration this example ships:

```yaml file=home/config.yaml
# What goes under ~/.ramp. The address is a documentation address (RFC 5737),
# not a machine on any network: replace it with your endpoint.
providers:
  - name: lan
    url: http://192.0.2.10:8000

model:
  default: lan/example-model

agent:
  max_iterations: 20
```

A fragment that would be valid anywhere in a config file; every key it names is
one `waive config --explain` describes:

```yaml config
agent:
  max_iterations: 20
tui:
  density: compact
```

A project file. `hooks` is gated -- it loads only after `waive trust` -- while
`agent.max_iterations` loads untrusted as well:

```yaml project
hooks:
  - event: pre_tool
    tools: [write_file, patch]
    command: "sh .ramp/hooks/template-hook.sh"
agent:
  max_iterations: 12
```

An MCP server list, the shape of `~/.ramp/profiles/default/mcp_servers.yaml`:

```yaml mcp
servers:
  - name: template
    command: python3
    args: [template_server.py]
```

Slash commands the TUI answers; each line names one that exists:

```text tui
/help     list every slash command
/model    switch models for this session
```

## Variations

```bash doc reason=illustrative
waive run --json "say hello" | jq -r .type
```

Verified by `test_template_run_block_executes_through_the_scripted_cli`,
`test_template_json_block_matches_the_stream`, `test_template_config_block_shows_the_project_override`.
