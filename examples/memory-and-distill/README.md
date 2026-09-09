---
title: Memory and distillation
tags: [project, extensibility]
needs: [none]
tested-by: tests/examples/test_memory_and_distill.py
---
# Memory and distillation

## What

Memory is markdown, one file per scope, under
`~/.ramp/profiles/default/memory/`. Every line of it is rendered into every prompt,
so it is small on purpose: `memory.budget` is a character count, and past it the
newest lines are the ones the model stops seeing — `ramp memory list` says which.

Two scopes are the ones ramp writes for itself: `project` for constraints of the
work, `user` for how you like work done — distillation rejects a fact scoped to
anything else. You write entries by hand with `ramp memory add`, the model writes them with
its `memory` tool, and `ramp memory distill` asks the mechanical model what a
finished session taught and writes what it says. Distilled lines carry provenance —
`(from session abc12345, 2026-09-09)` — so one session's additions can be dropped
together.

Distillation also proposes *skills*: a procedure worked out in a session becomes a
staged proposal rather than an installed skill, because a skill nobody read is a
procedure the model will follow next time. See [../skills/](../skills/) for the
review side.

## Files

- [home/config.yaml](home/config.yaml) — a 2,000-character memory budget

## Run

Add a fact by hand. The scope defaults to `project`; `--scope user` records a
preference of yours instead.

```bash run id=add
ramp memory add "Deploys only work from the staging box"
```

```text output id=add
✓ remembered in project
```

`ramp memory list` prints every scope, then how much of the budget is spent.

```bash run id=list
ramp memory list
```

```text output id=list
project
  - Deploys only work from the staging box
budget 2000
```

`ramp memory forget` takes a substring, not the whole line.

```bash run id=forget
ramp memory forget "staging box"
```

```text output id=forget
✓ removed from project
```

Distillation reads a finished session. Two commands make one worth reading: a session
of fewer than four visible messages is refused without asking the model anything.

```bash run id=session
ramp run --quiet "add a retry to the fetch helper"
ramp continue "note what you learned about deploys"
```

Then ask what it taught. The command runs the question twice — once to show you, once
to write — so `--apply` costs two completions on the mechanical model.

```bash run id=distill
ramp memory distill --apply
```

```text output id=distill
+  Deploys only work from the staging box
+ create deploy-runbook (worked out over two sessions)
1 fact(s) remembered, 1 proposal(s) staged
```

Each `+` line is one fact kept. The scope it went to is missing from that line —
`ramp/cli/main.py:2233` prints it as `[{fact.scope}]`, which Rich reads as markup and
drops — so `ramp memory list` is where you see that this one landed in `project`.

## What to expect

The fact lands in `~/.ramp/profiles/default/memory/project.md` with its provenance
suffix; the skill lands in `~/.ramp/profiles/default/skills/.proposals/`, invisible
to the loader until `ramp skills review deploy-runbook` applies it.

Nothing is half-applied: the reply is one fenced JSON block, parsed and validated
whole, and a malformed one is recorded as an error against the session and writes
nothing. A session distilled once is not distilled again unless it grew or you pass
`--force`, and `NOTHING` — a legal answer, and the common one — costs one completion
and writes nothing.

The configuration this example ships:

```yaml file=home/config.yaml
# What goes under ~/.ramp. The address is a documentation address (RFC 5737),
# not a machine on any network: replace it with your endpoint.
providers:
  - name: lan
    url: http://192.0.2.10:8000

model:
  default: lan/example-model

memory:
  # Characters, not tokens -- roughly 250 tokens per thousand characters. Past the
  # budget the *newest* lines are the ones the model stops seeing, and
  # `ramp memory list` says which.
  budget: 2000
```

To distil every session as it closes instead of asking by hand, at the cost of one
completion per session:

```yaml config
memory:
  budget: 2000
  distill_on_end: true
```

## Variations

Show what would be kept without writing anything. It is the same completion — the
`+` lines below are the ones `--apply` prints — and the difference is the `✓` line,
which is where the writing happens:

```bash run id=dry-run
ramp memory distill --dry-run
```

```text output id=dry-run
+  Deploys only work from the staging box
+ create deploy-runbook (worked out over two sessions)
```

Drop everything one session contributed, by the provenance suffix its lines carry.
`<SESSION>` is the eight characters `ramp memory list` shows in the suffix:

```bash run id=forget-session
ramp memory forget "from session <SESSION>"
```

```text output id=forget-session
✓ removed from project
```

Verified by `test_add_list_and_forget_round_trip`,
`test_distill_writes_provenance_and_stages_a_proposal`,
`test_dry_run_prints_the_same_facts_and_writes_nothing` and
`test_forget_drops_a_whole_session_by_its_provenance`.
