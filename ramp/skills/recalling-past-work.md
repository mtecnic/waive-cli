---
name: recalling-past-work
description: What belongs in memory, and when to search old sessions instead
---

# Recalling past work

Two different tools, and the common mistake is using the wrong one.

## `session_search` — what happened

Full-text search over previous conversations in this project. Reach for it when the user
refers to something you have no record of: "like we did last week", "the fix we tried
before", "that error again".

It is the right tool for events. What was decided, what was tried, what broke.

## `memory` — what is true

Durable facts that will still hold next week. Preferences, project constraints not
visible in the code, environment quirks you had to discover.

Write memories as **statements of fact, not instructions to yourself**:

- ✅ `The user prefers short answers with no preamble.`
- ❌ `Always answer briefly.`
- ✅ `This project uses uv, not pip; tests run with uv run pytest -q.`
- ❌ `Run tests with uv run pytest -q.`

An imperative memory gets re-read as a command in a later session where it does not
apply, and quietly distorts unrelated work.

## What does not belong in memory

Task progress. What you just finished. PR or issue numbers. "Phase 3 done." File counts.
Anything tied to this conversation. If it will be stale in a week it is not a memory —
it is either a task-list item, or something `session_search` will find later anyway.

## Pitfalls

- Memory is injected into every prompt, so it costs context on every turn forever. Keep
  it short and high-signal.
- Do not record a fact you have not verified. A wrong memory is worse than none because
  it survives.
- If a memory turns out to be wrong, remove it. Do not add a second one contradicting it.
