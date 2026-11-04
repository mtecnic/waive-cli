---
title: Permissions
tags: [security, headless]
needs: [git]
tested-by: tests/examples/test_permissions.py
---
# Permissions

## What

Every tool call that reads, writes, runs a shell command or reaches the network is
resolved to allow or deny first. The answer comes from a coarse verb the tool
declares -- `read`, `write`, `edit`, `bash`, `delete`, `network`,
`external_directory` -- the mode's preset for that verb, and any rule whose path
pattern matches. Rules are consulted before presets, and among rules the more
specific pattern wins rather than the first or the last declared.

This example ships a home config and a project config, runs one turn under both,
reads the decisions back with `waive audit`, and puts the tree back with `waive undo`.

Two things sit outside that resolution. A protected path -- a `.env` file, an ssh
key, Waive's own state -- is refused for reading and writing in every mode, and no
rule and no `--yes` lifts it; only `permission.unprotect` does. And a project's
`.ramp.yaml` may only tighten: a mode above the home's is dropped with a warning, and
so is any rule whose policy is `auto`. `git pull` rewrites that file silently, so
loosening is not a decision the file gets to make.

## Files

- [home/config.yaml](home/config.yaml) -- modes, rules, findings, protected paths,
  and what each one changes
- [workspace/.ramp.yaml](workspace/.ramp.yaml) -- the project half: lowers the mode to
  `safe` and denies writes to `*.lock`
- [workspace/src/app.py](workspace/src/app.py) -- the file the agent writes
- [workspace/deps.lock](workspace/deps.lock) -- the file it is refused

## Run

Copy `workspace/` into a git repository and `home/` into `~/.ramp`, then run from
inside the project. The model is scripted to do what a real one did: edit
`src/app.py`, then rewrite `deps.lock`.

```bash run id=rules
waive run --yes --quiet "add a greeting to the module and refresh the lock file"
```

```text output id=rules
denied: write deps.lock
wrote src/app.py; deps.lock was refused
```

`--yes` answers the mode's prompts: under `safe` a write asks, so `src/app.py` needed
an answer and got one. It does not answer a `deny` rule, because a deny is not a
question -- `deps.lock` is byte-identical afterwards, and the model was told why, so
it can report the refusal instead of retrying it.

Every decision is recorded, subagents included.

```bash run id=audit
waive audit
```

```text output id=audit
src/app.py
allowed
deps.lock
denied
rule match
```

The `reason` column is a fixed code rather than prose: `rule match`, `preset allow`,
`preset deny`, `user denied`, `non interactive`, `risk finding`, `hook blocked`,
`session grant`.

Before the first mutating call of a turn Waive writes a git tree object for the working
tree. It is not a commit: the branch, the index and the reflog are untouched.

```bash run id=checkpoints
waive checkpoints
```

```text output id=checkpoints
add a greeting to the module and refresh the lock file
waive undo
```

```bash run id=undo
waive undo --yes
```

```text output id=undo
checkpoint 1
M src/app.py
reverted 1 file(s)
```

Restoring is a checkout of the snapshot tree, so files created after the checkpoint
are listed and left in place: the tree cannot know whether a new file is wanted.

## What to expect

The home configuration:

```yaml file=home/config.yaml
# What goes under ~/.ramp. The address is a documentation address (RFC 5737),
# not a machine on any network: replace it with your endpoint.
providers:
  - name: lan
    url: http://192.0.2.10:8000

model:
  default: lan/example-model

permission:
  # dev: reads and file edits proceed, shell and deletes ask. The other presets are
  # safe (edits ask too), auto (shell proceeds) and plan (nothing mutating is even
  # offered). A project's .ramp.yaml may move this down, never up.
  mode: dev
  # A rule beats the preset for the action and path it names. When two rules match,
  # the more specific pattern wins -- not the first or the last declared.
  rules:
    - action: write
      path_pattern: "**/*.generated.*"
      policy: deny
    - action: bash
      policy: ask
  # Shell-risk findings that may run unasked where the policy is already `auto`.
  # Empty means every finding asks, and an unattended run refuses it. The deny tier --
  # pinned access to a protected path -- is never accepted, whatever is listed here.
  accept_findings:
    - opaque_shell
  # Extra paths no tool may read or write, in any mode, on top of the built-in set
  # (.env files, ssh and gpg keys, ~/.aws/credentials, Waive's own state).
  protect:
    - "**/deploy/*.pem"
  # Exemptions from the built-in set. Empty here: widening it is the one direction
  # that gives a guarantee away.
  unprotect: []

agent:
  # A git snapshot before the first mutating call of a turn, so `waive undo` can put
  # the tree back. Off means no checkpoints and nothing for undo to restore.
  checkpoint_enabled: true
```

The project half. Nothing in it is gated, so it loads in an untrusted directory too;
the `plain` word on the block says so, because a project block with nothing
executable in it is otherwise assumed to be a mistake.

```yaml project plain
permission:
  mode: safe
  rules:
    - action: write
      path_pattern: "**/*.lock"
      policy: deny
```

## Variations

Without `--yes`, an unattended run refuses every `ask` -- and it refuses without
reading anything. The headless prompt checks `stdin.isatty()` first and, on a pipe,
returns an empty answer without printing the question; an empty answer is not "yes", so
the call is denied. Feeding `y` in on stdin changes nothing. `--yes` pre-approves the
prompts; it is a different statement from "nobody is here", and the two are decided
separately.

```bash doc reason=interactive
waive run "run the migration script"
```

Only the refusals:

```bash doc reason=illustrative
waive audit --denied
```

`--json` prints one object per decision. Today those objects are written through the
same console the table uses, so a record longer than the terminal width is wrapped
across lines and `jq` sees a truncated object (`ramp/cli/main.py:1266`); until that is
one raw write, read the table.

```bash doc reason=illustrative
waive audit --json
```

Preview one checkpoint without applying it:

```bash doc reason=illustrative
waive undo 1 --dry-run
```

Verified by `test_a_deny_rule_refuses_what_yes_would_have_allowed`,
`test_audit_lists_both_decisions`, `test_checkpoints_then_undo_restores_the_file`.
