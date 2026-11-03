---
title: Project config
tags: [project, security]
needs: [none]
tested-by: tests/examples/test_project_config.py
---
# Project config

## What

A repository can carry its own settings in `.ramp.yaml`, and a directory of its own
skills in `.ramp/skills`. Cloning that repository must not be code execution, so the
keys that run code or change what the model is told is instruction -- `hooks`,
`skills.paths`, `providers`, `archive`, `web.url`, `permission.plan_notes`, `profile`
-- load only after `waive trust`. Everything else loads on sight.

`waive trust --show` lists what the file wants before you answer. The grant is recorded
against a digest of the gated part alone, in `~/.ramp/trusted.yaml` rather than in a
profile -- the project can select the profile, so the lookup has to happen first --
and it is re-asked when that part changes. Editing `agent.max_iterations` does not
re-prompt.

`waive init` is the other half: it asks the model to read the repository and write the
instruction file Waive will load on every later run.

## Files

- [workspace/.ramp.yaml](workspace/.ramp.yaml) -- a `session_start` hook and a skills
  directory (both gated), and an iteration limit (not)
- [workspace/.ramp/skills/deploy.md](workspace/.ramp/skills/deploy.md) -- a project
  skill, indexed once the directory is trusted
- [workspace/team-skills/release-notes.md](workspace/team-skills/release-notes.md) --
  a skill in the directory `skills.paths` names

## Run

Copy `workspace/` into a project and run from inside it. `waive trust` has no `--dir`
of its own beyond an optional positional argument, so these are all run in place.

An untrusted directory still works. It says what it left out, on stderr-facing
console, and carries on:

```bash run id=untrusted
waive run --quiet "list the deploy steps"
```

```text output id=untrusted
project config not trusted; skipped: hook: touch .ramp-hook-ran
```

The hook did not run, and neither skills directory was indexed. To see the whole list
without answering anything:

```bash run id=show
waive trust --show
```

```text output id=show
hook: touch .ramp-hook-ran
skills from: team-skills
skills from: .ramp/skills (in this project)
not trusted
```

The digest printed beside "not trusted" covers those three lines and nothing else.

```bash run id=trust
waive trust --yes
```

```text output id=trust
✓ trusted
```

Now the same run loads them. The `session_start` hook leaves `.ramp-hook-ran` in the
project, which is how this example proves it ran at all:

```bash run id=hooked
waive run --quiet "list the deploy steps"
```

```text output id=hooked
run make check, bump the version, tag it
```

Revoking forgets the grant; the next run is back to the first output.

```bash run id=revoke
waive trust --revoke
```

```text output id=revoke
✓ revoked
```

`waive init` writes the instruction file. It takes the *last* fenced block of the
model's reply, so the model may think out loud first; with `--yes` it writes without
a second question. `AGENTS.md` is the default name, and an existing `CLAUDE.md` or
`AGENTS.md` is updated instead of a second file being added beside it.

```bash run id=init
waive init --yes
```

```text output id=init
creating AGENTS.md
3 lines
```

## What to expect

The project file:

```yaml file=workspace/.ramp.yaml
# A project config, shipped under its real name. It has two kinds of key.
#
# Gated -- `hooks` and `skills.paths` here -- runs code or changes what the model is
# told is instruction. Those load only once the directory is trusted: `waive trust`.
# The gate is re-asked when the gated part changes, and only when it changes.
hooks:
  - event: session_start
    command: "touch .ramp-hook-ran"

skills:
  # Any directory of skill files. A project's own `.ramp/skills` is indexed on its own
  # once the directory is trusted; this key is how a directory somewhere else -- a
  # shared checkout, a sibling repository -- is indexed too.
  paths:
    - team-skills

# Not gated: it changes how waive behaves, not what runs. It loads in an untrusted
# directory like any other setting.
agent:
  max_iterations: 12
```

Untrusted, that file loads as `agent.max_iterations: 12` with `hooks: []` and
`skills.paths: []`. Trusted, it loads whole.

## Variations

Every directory trusted on this machine, with what each was granted:

```bash doc reason=illustrative
waive trust --list
```

Trust a directory you are not standing in:

```bash doc reason=illustrative
waive trust ../other-project --yes
```

Guidance for `waive init` to fold into the draft, and a specific model for it:

```bash doc reason=live-model
waive init --model lan/example-model "we deploy with make release; never edit generated/"
```

Verified by `test_an_untrusted_project_says_what_it_skipped`,
`test_trust_show_lists_the_gated_parts`, `test_granting_trust_runs_the_hook`,
`test_revoking_forgets_the_grant`, `test_init_writes_the_last_fenced_block`.
