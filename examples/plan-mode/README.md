---
title: Plan mode
tags: [security, headless]
needs: [none]
tested-by: tests/examples/test_plan_mode.py
---
# Plan mode

## What

Plan mode is the agent with its writing hands tied: it reads, searches, runs
read-only commands and asks the network, and every tool that changes a file is
withheld. What it produces is a plan — and then one act, the approval, flips the
whole thing at once: the permission preset, the read-only flag on the live loop,
`PLAN.md`, and a task list seeded from the plan's own checkboxes.

Headless has nobody to click a modal, so `--execute` *is* the approval. Without it
the plan is printed, written to `PLAN.md`, and the run stops there.

The one exception to "changes nothing" is the plan's own notes:
`permission.plan_notes` is a list of globs `write_file` and `patch` may still touch
while planning. The default list is the plan, `NOTES.md`, `DEVLOG.md` and logs —
files whose deletion loses no work of yours.

## Files

- [home/config.yaml](home/config.yaml) — a `permission.plan_notes` list that adds a
  research directory
- [workspace/fetch.py](workspace/fetch.py) — the file the plan is about

## Run

Plan only. The model investigates and answers with a plan; nothing in the workspace
changes except `PLAN.md`.

```bash run id=plan
waive run --plan "add retries to the fetch helper"
```

```text output id=plan
plan written to PLAN.md
```

If the model reaches for a project file anyway, the write is refused with the list of
what it *may* write — the model's next move is a plan, not a retry.

```bash run id=refuse
waive run --plan "rewrite the fetch helper with retries"
```

```text output id=refuse
▸ write_file
✗ [permission_denied] fetch.py is a project file
plan mode is active
```

Approve and carry it out in one command. `--execute` is the approval; `--auto` says
where approval lands — and with `--plan`, naming a landing mode implies `--execute`,
because approving into a mode you never run would be a flag that does nothing.

```bash run id=execute
waive run --plan --execute --auto "add retries to the fetch helper"
```

```text output id=execute
plan approved (auto) · executing
✓ overwrote fetch.py
changed: fetch.py
```

## What to expect

Without `--execute`, `PLAN.md` holds the plan and the workspace is otherwise
byte-identical. With it, `PLAN.md` is written from the `exit_plan` call, the plan's
checkbox steps are seeded into the task list, and the execution turn starts with the
plan already agreed.

`PLAN.md` and `DEVLOG.md` are in Waive's own `.gitignore` for the repository they were
built in; in your project, decide whether a plan is a commitment or a scratch file
before the first one lands.

The configuration this example ships:

```yaml file=home/config.yaml
# What goes under ~/.ramp. The address is a documentation address (RFC 5737),
# not a machine on any network: replace it with your endpoint.
providers:
  - name: lan
    url: http://192.0.2.10:8000

model:
  default: lan/example-model

permission:
  # What plan mode may still write. This list REPLACES the default one
  # (**/PLAN.md, **/*.plan.md, **/NOTES.md, **/DEVLOG.md, devlog/**, logs/**,
  # **/*.log), so PLAN.md is repeated here on purpose. The test for adding a
  # pattern: deleting anything that matches it must lose no work of yours.
  plan_notes:
    - "**/PLAN.md"
    - "**/DEVLOG.md"
    - "docs/research/**"
```

## Variations

Land in manual mode instead, where every change asks before it happens. There is
someone at the keyboard by assumption; run it in a terminal, not a pipe.

```bash doc reason=interactive
waive run --plan --safe "add retries to the fetch helper"
```

In the TUI, shift+tab cycles the same dial and the approval is a modal rather than a
flag; `waive tui` starts wherever `permission.mode` says.

```bash doc reason=interactive
waive tui
```

Verified by `test_plan_only_writes_the_plan_file`,
`test_a_project_write_is_refused_while_planning`,
`test_execute_lands_the_plan_and_does_the_work`.
