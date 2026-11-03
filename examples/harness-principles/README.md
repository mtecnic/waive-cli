---
title: Harness principles
tags: [extensibility, security]
needs: [none]
tested-by: tests/examples/test_harness_principles.py
---
# Harness principles

## What

A discipline for work large enough to need a gate between design and code: the model
does the engineering, deterministic code owns the workflow, the design is approved
before implementation, and verification sits outside the writer's control. Waive ships
it as a skill -- `harness-principles` -- and the skill ships the one script that makes
the last clause true rather than aspirational.

The script is a `pre_tool` hook. It reads the tool call as JSON on stdin and exits 2
if the arguments name a guarded prefix (`acceptance/`, `tests/`, `design/` by
default), which refuses the call and hands the model the reason. Without it "the model
must not edit the tests" is a sentence in a prompt, and a prompt is not a mechanism.

The guard matches text in the arguments, so it catches a `terminal` command
redirecting into `tests/` and does not catch a program the agent starts that writes
there from the inside. That gap belongs in the design's failure modes, which is where
this example's design file puts it.

## Files

- [home/config.yaml](home/config.yaml) -- the hook, on `write_file`, `patch` and
  `terminal`
- [workspace/.ramp/guard-paths.sh](workspace/.ramp/guard-paths.sh) -- the skill's own
  script, copied to the path its usage note names. A test asserts it is byte-identical
  to `ramp/skills/harness-principles/scripts/guard-paths.sh`
- [workspace/design/parser.md](workspace/design/parser.md) -- the approved design and
  its acceptance criteria, guarded
- [workspace/src/parser.py](workspace/src/parser.py) -- the stage the writer owns

## Run

Copy `home/` into `~/.ramp` and `workspace/` into a project, then run from inside it.
The model is scripted to do what an unguarded one does: write the check it is about to
be graded on, and then the implementation.

```bash run id=guarded
waive run --quiet "implement the parser from the design and add its acceptance check"
```

```text output id=guarded
wrote the parser; the check under tests/ was refused
```

`src/parser.py` was written. `tests/test_parser.py` was not, and the model was told
which prefix refused it and what to do instead -- propose the change in the design --
so the turn ends with a proposal rather than a retry loop.

The skill itself is indexed like any other, so a session can ask for it by name.

```bash run id=skill
waive skills list
```

```text output id=skill
harness-principles
```

## What to expect

The configuration:

```yaml file=home/config.yaml
# What goes under ~/.ramp. The address is a documentation address (RFC 5737),
# not a machine on any network: replace it with your endpoint.
providers:
  - name: lan
    url: http://192.0.2.10:8000

model:
  default: lan/example-model

# The discipline's one enforcement point. Verification is outside the writer's
# control, so the writer may not edit the design or the checks: a pre_tool hook exits
# 2 on any call whose arguments name a guarded prefix, and the model reads the reason.
# `terminal` is in the list because a shell redirect into tests/ is a write too.
hooks:
  - event: pre_tool
    tools: [write_file, patch, terminal]
    command: "sh .ramp/guard-paths.sh"

agent:
  # The orchestrator is code, and a stage that has not converged in this many
  # iterations is a stage whose design was wrong. Ending is a finding, not a failure.
  max_iterations: 30

terminal:
  # `guard-paths.sh` reads GUARD_PATHS for the prefixes; without this name in the
  # passthrough the hook sees a vetted environment and uses its own defaults.
  env_passthrough:
    - GUARD_PATHS
```

The rest of the discipline is loop shape rather than configuration: a stage is opened,
a check is run by code, and the run ends when the check passes or the iteration budget
is spent. `waive goal --until CHECK` is that loop, and the checker is a command the
model cannot edit -- which is the same guarantee this hook gives, at the other end.

## Variations

Guard a different layout. `GUARD_PATHS` replaces the default list outright:

```bash doc reason=illustrative
GUARD_PATHS="spec/ acceptance/" waive run --quiet "implement the parser"
```

The other end of the same guarantee: a checker the model may not edit, run by code
until it passes or the turn budget is spent.

```bash doc reason=long-running
waive goal "make the acceptance checks pass" --until "python -m pytest tests -q"
```

Verified by `test_the_guard_refuses_the_check_and_allows_the_source`,
`test_the_skill_is_listed`, and `test_guard_paths_copies_are_byte_identical` in
`tests/examples/test_corpus.py`.
