---
title: Delegation
tags: [multi-agent]
needs: [git]
tested-by: tests/examples/test_delegation.py
---
# Delegation

## What

`delegate` sends a subagent to find something out, or to make a change, and gives the
parent back a paragraph instead of a file. Reading a module yourself costs its whole
text for the rest of the turn; delegating costs the answer.

Writing subagents are isolated with git worktrees, not locks. Each gets a real
worktree seeded from the parent's *working* tree — untracked files included, ignored
files not — works there, and its diff is applied back with `git apply` when it
finishes. Every file tool resolves through the tool context's workdir, so pointing
that at a worktree is the whole isolation; no tool changed to make this work.

Two things follow from that, and they are the two things to design around:

- **Partition the work.** Two subagents editing one file do not merge; the second
  one's patch is rejected and the parent is told which files were skipped and why.
- **Depth stays 1.** A subagent has no delegator, so `delegate` is not even offered
  to it — it cannot spawn its own.

## Files

- [home/config.yaml](home/config.yaml) — `agent.max_subagents`, the subagent role
  chain, and the per-subagent iteration and time ceilings
- [workspace/alpha.py](workspace/alpha.py), [workspace/beta.py](workspace/beta.py) —
  two modules with the same function name, one subagent each

## Run

A change split across two files. Each subagent works in its own worktree and both
diffs land in your tree.

```bash run id=split
waive run "rename helper to double in alpha.py and beta.py, one subagent each"
```

```text output id=split
▸ delegate
changed: alpha.py, beta.py
```

Investigation is the same tool with `write` left off. Nothing is isolated because
nothing is written: the subagent reads in your directory and answers.

```bash run id=investigate
waive run "where is the doubling logic, and do the two modules agree?"
```

```text output id=investigate
▸ delegate
```

`delegate` stays available in plan mode — investigating with subagents is still
investigating — but `write=true` is refused there by the tool itself.

```bash run id=plan
waive run --plan "rename helper to double in alpha.py and beta.py"
```

```text output id=plan
plan mode is active, so subagents cannot change files
```

## What to expect

The parent's context gets the summary and the list of changed files, never the diff:
a patch is routinely larger than everything else in the turn put together, and the
files are in the parent's own tree to read.

The worktree is removed in a `finally`, including on timeout and cancellation — a
stranded one makes every later delegation with the same name fail. Build artefacts
never travel back: the changed-file list is filtered through Waive's ignore rules,
because a `.pyc` written when a subagent imported a module to check its work once
made `git apply` reject the whole patch, taking a good one-line edit with it.

Subagents get no checkpointer. The parent checkpoints before the `delegate` call, so
`waive undo` undoes the delegation as a unit rather than one subagent of it.

The configuration this example ships:

```yaml file=home/config.yaml
# What goes under ~/.ramp. The addresses are documentation addresses (RFC 5737),
# not machines on any network: replace them with your endpoints.
providers:
  - name: lan
    url: http://192.0.2.10:8000
  - name: lan2
    url: http://192.0.2.11:8000

model:
  default: lan/example-model
  # Subagents prefer an endpoint the main agent is not on: the measured throughput
  # knee belongs to one server, so a subagent sharing the orchestrator's box is a
  # queue, not parallelism. The second entry is that role's fallback.
  roles:
    main: [lan/example-model]
    subagent: [lan2/example-model, lan/example-model]

agent:
  # How many subagents run at once. A call may carry up to 12 goals; the rest queue
  # behind this semaphore rather than being refused.
  max_subagents: 2
  # Each subagent's own iteration ceiling, and the wall-clock it may take before the
  # parent abandons it and removes its worktree.
  subagent_max_iterations: 20
  delegate_timeout: 600
```

## Variations

Watch what the subagents are doing while they run — the TUI folds each one's activity
into its own line:

```bash doc reason=interactive
waive tui
```

Verified by `test_two_subagents_on_separate_files_both_land`,
`test_investigation_changes_nothing`,
`test_plan_mode_refuses_a_writing_delegation`.
