---
name: harness-principles
description: Spec-first build discipline; checks the writer cannot touch
---

# Harness principles

Use this when the user wants a change built with a gate between design and code, or
asks for "spec first", "acceptance criteria", "the model must not edit the tests", or a
build the team can audit afterwards. It is a discipline for non-trivial work; a
one-line fix does not need a design file.

The thesis in one line: **the model does engineering, deterministic code owns the
workflow, design is approved before implementation, and verification is outside the
writer's control.** Everything below is that sentence applied.

## The role split

- **Orchestrator** is code: it opens stages, runs gates, retries, and decides when work
  is done. In Waive that is `waive goal --until CHECK` (or `--metric`), a `turn_complete`
  hook, and the permission mode. Never the model's own judgement of "finished".
- **Writer** is the model: it proposes a design and writes product code inside the
  stage the orchestrator opened.
- **Checker** is a separate, read-only surface: tests, linters, type checks, the
  acceptance script. The writer cannot edit checker code, fixtures, or the gate that
  runs them. *A check that can be edited by the agent being judged is not a check.*

## Stages, and what each may do

```
intake → design → approve → implement → verify → integrate
```

| stage | mode | writes allowed | leaves with |
|---|---|---|---|
| intake | plan | none | questions answered, scope agreed |
| design | plan | `design/<name>.md`, `acceptance/<name>.sh` | the two artifacts |
| approve | -- | none | a human's yes, recorded (commit hash of the artifacts) |
| implement | normal | product code only | commits |
| verify | -- | none | `acceptance/<name>.sh` exits 0, lint and types clean |
| integrate | normal | commit, PR | the hashes in the PR text |

Autonomy is earned by passing gates, not granted at intake: start in plan mode, switch
to a writing mode only once the design is approved, and never hand out unconstrained
shell and write access to produce a spec.

## The design artifact

`design/<name>.md`, in the repo, versioned. Sections, all required, "none" is a legal
answer:

1. **Goal** -- one paragraph, what is true afterwards that is not true now.
2. **Constraints** -- what must not change (interfaces, performance, dependencies).
3. **Interfaces** -- signatures, schemas, CLI flags, file formats.
4. **Acceptance** -- the commands that must exit 0. Prose acceptance is a smell.
5. **Out of scope** -- the adjacent things this deliberately does not do.
6. **Failure modes** -- what goes wrong and how the user will see it.

`acceptance/<name>.sh` is the executable form of section 4. Design is satisfied *iff*
it exits 0.

Record the approval as the commit hash of those two files. That is the spec hash: the
implement stage is built against it, and a change to either file afterwards is a
failed check, not a conversation.

## Spec changes are a new cycle

When the spec turns out wrong mid-build: stop, say so, and open a design revision. The
revision goes through the same approval. Note in the design file what changed and why,
with the old and new hashes. Do not "quietly fix the spec" while writing code: a spec
that drifts to match the code proves nothing.

## Making the checker untouchable in ramp

Two mechanisms, use both:

- **A `pre_tool` hook** refusing writes under the check paths. `scripts/guard-paths.sh`
  here is ready to use; it reads the tool's arguments from stdin and exits 2, which
  blocks the call, when the path is under `acceptance/`, `tests/`, or `design/` after
  approval. Put it in `.ramp.yaml` (the project must be `waive trust`ed) or the user's
  config:

  ```yaml
  hooks:
    - event: pre_tool
      tools: [write_file, patch, terminal]
      command: "sh .ramp/guard-paths.sh"
  ```

- **Plan mode for intake and design.** It is read-only for the workspace; the design
  files are the one thing the user then approves by switching mode. Do not write
  product code in plan mode and do not write design in a writing mode.

For the terminal tool, the hook can only see the command text; a shell redirection into
`tests/` is caught by the pattern, a program that writes there is not. Say so in the
design's failure modes rather than pretending the guard is complete.

## "Done" is a state the orchestrator reaches

Done means, all of: the approved spec hash matches the design files at HEAD, the
acceptance script exits 0, lint and type checks pass, a smoke path of the actual
user-facing artifact ran, and the work is committed. Not "the model said it finished".
If a check cannot be automated yet, the gate is a human's yes -- still outside the
writer.

## Ratchet, don't loosen

When a class of failure repeats, add a structural guard: a linter rule, a test, a
schema, a protected path. Do not add a paragraph to the prompt and call it fixed.
Guards tighten only after a real failure; do not pre-load speculative constraints
that block useful work.

## Observability

Log stage transitions, spec hashes and check output where a person can find them
later: the design file's history, the PR text, `telemetry.sinks: [jsonl]` for tool
calls and turns. The operator must be able to answer: what was approved, what ran, what
failed, what changed. If a run cannot be replayed from logs plus git, the harness is
incomplete.

## Anti-patterns to refuse

- A model-owned loop with no external stop condition.
- A writer that edits its own tests, fixtures, or acceptance files.
- "We'll just prompt it to follow the spec."
- Design discussion and implementation in the same unconstrained session.
- A better model as a substitute for a gate.

## What to emit when the harness itself changes

A short design for the change (stage map plus permission matrix), the orchestrator
code that owns the loop, the isolated checker surface, an acceptance test of the
harness itself (the writer cannot mutate check files; an unapproved design cannot reach
implement), and a one-page operator note on how a human approves a spec and revises one.
