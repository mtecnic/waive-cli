---
title: Hooks
tags: [extensibility, automation]
needs: [git]
tested-by: tests/examples/test_hooks.py
---
# Hooks

## What

A hook is a shell command Waive runs at a point in a session's life, without any change
to Waive. The events, in the order a session meets them, are `session_start`,
`user_prompt`, `pre_tool`, `post_tool`, `pre_compact`, `turn_complete` and
`session_end`.

The contract is small enough to state whole. Waive runs the command line under
`/bin/bash -c` in the workdir with the call as JSON on stdin -- `event`, `session_id`,
`cwd`, and per event `tool_name`/`arguments`/`result`, `prompt`,
`text`/`iterations`/`files_changed`, `trigger` -- and with `RAMP_HOOK_EVENT` and
`RAMP_SESSION_ID` in its environment; `{tool}`, `{path}`, `{args}` and `{result}` are
substituted into the command line, shell-quoted, for one-liners. **Exit 2 blocks**: a
`pre_tool` call is refused, a `user_prompt` turn is not started, a `turn_complete` is
not final, and the model reads the hook's output as the reason. On any other event a
non-zero exit is reported and the session carries on -- unless the hook sets
`block_on_failure: true`, which makes any non-zero exit block on any event. The other
per-hook key is `timeout`, 30 seconds by default. Stdout that parses as a JSON object
may carry `context` (appended to a `user_prompt` turn's prompt) or `reason`.

`bash` is what Waive spawns, not what these scripts are written in: the commands below
all read `sh .ramp/hooks/<name>.sh`, so the scripts stay POSIX and portable while the
command line itself may use a bashism. A machine with no `/bin/bash` runs no hooks at
all.

A hook gets a vetted environment rather than Waive's own, so the three variables these
scripts read are named in `terminal.env_passthrough`. Without that they are simply
absent and the defaults apply.

## Files

- [home/config.yaml](home/config.yaml) -- five hooks, one per event worth an example
- [workspace/.ramp/hooks/guard-paths.sh](workspace/.ramp/hooks/guard-paths.sh) --
  `pre_tool`: refuse any write under `acceptance/`, `tests/` or `design/`. Byte-identical
  to the script the `harness-principles` skill ships
- [workspace/.ramp/hooks/inject-context.sh](workspace/.ramp/hooks/inject-context.sh)
  -- `user_prompt`: put the current branch in front of the model
- [workspace/.ramp/hooks/format.sh](workspace/.ramp/hooks/format.sh) -- `post_tool`:
  strip trailing whitespace from the file just written
- [workspace/.ramp/hooks/tests-must-pass.sh](workspace/.ramp/hooks/tests-must-pass.sh)
  -- `turn_complete`: exit 2 while `$TEST_CMD` fails
- [workspace/.ramp/hooks/notify.sh](workspace/.ramp/hooks/notify.sh) -- `session_end`:
  append a line to `$NOTIFY_LOG`
- [workspace/src/app.py](workspace/src/app.py) -- the file the formatter tidies

## Run

Copy `home/` into `~/.ramp` and `workspace/` into a git repository, then run from
inside it. `TEST_CMD=true` stands in for the project's real check so the example does
not run a test suite inside a test suite.

The model asks to write a file under `tests/`. `guard-paths.sh` exits 2, the call
never happens, and the model is told why -- so it reports the refusal instead of
retrying it:

```bash run id=guard
TEST_CMD=true NOTIFY_LOG=sessions.log waive run --quiet "add a regression test for the renderer"
```

```text output id=guard
the guard refused the write; the checker owns that path
```

The same run leaves `sessions.log` behind, written by the `session_end` hook.

A write the guard allows goes through, and `format.sh` tidies it afterwards. The model
wrote a line with three trailing spaces; the file on disk has none:

```bash run id=format
TEST_CMD=true NOTIFY_LOG=sessions.log waive run --quiet "tidy the renderer"
```

```text output id=format
rewrote the renderer
```

## What to expect

The configuration that wires all five:

```yaml file=home/config.yaml
# What goes under ~/.ramp. The address is a documentation address (RFC 5737),
# not a machine on any network: replace it with your endpoint.
providers:
  - name: lan
    url: http://192.0.2.10:8000

model:
  default: lan/example-model

# Five hooks, one per event worth an example. Waive runs a hook's command line under
# /bin/bash -c in the workdir, with the call as JSON on stdin and {tool} {path} {args}
# {result} substituted in, shell-quoted. Exit 2 blocks a pre_tool call, a user_prompt
# turn or a turn_complete; on any other event a non-zero exit is reported and the turn
# goes on -- unless the hook sets block_on_failure, which makes any non-zero exit block.
# Each hook also has a timeout, 30 seconds by default. The scripts below are POSIX sh,
# which is why every command line here calls sh rather than relying on the bash above.
hooks:
  # Refuse writes under the checker's own paths. Byte-identical to the script the
  # harness-principles skill ships, so a project that adopts the discipline copies
  # one file rather than reimplementing the rule.
  - event: pre_tool
    tools: [write_file, patch, terminal]
    command: "sh .ramp/hooks/guard-paths.sh"

  # Put the branch in front of the model before it reads the prompt. Stdout that
  # parses as a JSON object may carry "context", which is appended to the prompt.
  - event: user_prompt
    command: "sh .ramp/hooks/inject-context.sh"

  # Strip trailing whitespace from whatever was just written. post_tool cannot block:
  # the write already happened, so this repairs rather than refuses.
  - event: post_tool
    tools: [write_file, patch]
    command: "sh .ramp/hooks/format.sh {path}"

  # The turn is not over while $TEST_CMD fails. Exit 2 sends the model back with the
  # output as the reason; the turn's iteration limit still bounds the loop.
  - event: turn_complete
    command: "sh .ramp/hooks/tests-must-pass.sh"

  # One line per finished session, appended to $NOTIFY_LOG.
  - event: session_end
    command: "sh .ramp/hooks/notify.sh"

terminal:
  # A hook, like the agent's shell and every MCP server, gets a vetted environment
  # rather than Waive's own -- a keyring password has no business reaching a formatter.
  # These three are the names this example's hooks read.
  env_passthrough:
    - TEST_CMD
    - NOTIFY_LOG
    - GUARD_PATHS
```

The same hooks in a project file. `hooks` is gated, so this half loads only after
`waive trust`; `terminal.env_passthrough` is not, and loads either way:

```yaml project
hooks:
  - event: post_tool
    tools: [write_file, patch]
    command: "sh .ramp/hooks/format.sh {path}"
terminal:
  env_passthrough: [TEST_CMD]
```

A blocked `pre_tool` call reaches the model as an error result naming the hook, not as
a lifecycle event -- so an integration that wants to notice a block reads the tool
result's `metadata["hook_blocked"]`.

## Variations

Leave `TEST_CMD` unset and the `turn_complete` hook runs `pytest -q`, sending the
model back until it passes or the turn's iteration limit is reached:

```bash doc reason=long-running
waive run "make the failing test pass"
```

`guard-paths.sh` takes its prefixes from `GUARD_PATHS`, so the same script guards a
different layout:

```bash doc reason=illustrative
GUARD_PATHS="spec/ acceptance/" waive run --quiet "implement the parser"
```

Verified by `test_hook_case`, `test_every_shipped_hook_has_a_case`,
`test_the_guard_hook_refuses_a_write_through_the_cli`,
`test_the_format_hook_strips_trailing_whitespace`.
