---
name: writing-skills
description: How to write a skill worth loading, and when not to write one
---

# Writing skills

A skill is a procedure the next session will follow without having to rediscover it.
Write one with `skill_write` when you worked something out that was not obvious and will
be needed again: the exact invocation, the ordering that matters, the pitfall that cost
you a turn.

## When NOT to write one

- It is a fact, not a procedure → `memory`.
- It is progress on the current task → the task list.
- It is already obvious from the code or the README → nothing.
- You only did it once and it went fine → wait until it comes up again.

A library of thin skills is worse than a few thick ones: every skill costs a line of
index in the system prompt forever.

## The contract

```
---
name: lowercase-with-hyphens      # must match the filename
description: one line, under 70 characters, saying WHEN it applies
---
```

The description is routing, not summary. It is the only thing a future session sees
before deciding whether to load the body, and it is clipped at 70 characters — so put
the trigger first and the detail second.

- ✅ `Debug a failing Docker build without rebuilding from scratch each time`
- ❌ `A comprehensive guide to Docker` — says nothing about when to use it
- ❌ `Docker` — routes nothing

## The shape that works

```markdown
# Title

One sentence on what this is for.

## When to use this
Two or three concrete triggers. Say when NOT to, if there is an obvious wrong case.

## Prerequisites
Tools that must be installed, with the command to install them.

## Steps
1. Numbered, with exact commands. Not "configure the thing" but the literal line to run.
2. Say what correct output looks like, so a failure is recognisable.

## Verification
How to know it worked, as a command whose result is unambiguous.

## Pitfalls
What goes wrong, and what the failure looks like when it does.
```

The Pitfalls section is the part that earns the skill its place. Steps can be
reconstructed from documentation; the reason step 4 fails silently when a directory
already exists cannot.

## Rules

- **Exact commands, not descriptions of commands.** `uv run pytest tests/ -q`, not "run
  the tests".
- **Name only tools that exist here** — `read_file`, `search_files`, `patch`,
  `write_file`, `terminal`, `process`, `diagnostics`, `todo`, `delegate`, `memory`,
  `session_search`, `skill`. A skill telling a future session to call something absent
  produces a failed call and a confused turn.
- **Prefer the shell for anything specialised.** ramp has a persistent terminal, so a
  procedure that drives a CLI is completely portable. That is how most capability gets
  added here — not by adding tools.
- **No credentials.** Not in the body, not in the frontmatter, not in an example. Name
  the environment variable instead.
- Write it for someone who has not seen this conversation. That is exactly who reads it.

## Fixing one that was wrong

If you load a skill and it turns out to be out of date or misleading, fix it with
`skill_write(action="patch")` while you still remember what was wrong. A skill that
misleads twice is worse than no skill.

## Proposals

After a session, ramp may distil a procedure it saw into a *proposal*: a file under
`.proposals/` in the profile skills directory, next to the skills. A proposal is a
pending suggestion, not a skill -- it is never loaded and never listed. The user
reviews it with `waive skills proposals` and `waive skills review <name>`, which shows
the diff against the current skill and applies it on confirmation. If you notice a
proposal file, leave it to the user.
