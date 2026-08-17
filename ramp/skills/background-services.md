---
name: background-services
description: Run dev servers and long jobs without blocking the turn
---

# Background services

A foreground command blocks until it exits. For anything that does not exit — a dev
server, a watcher, a tail — that means the turn hangs until it times out.

## Starting one

Pass `background=true` to `terminal`. You get a process id back immediately.

```
terminal(command="npm run dev", background=true)
terminal(command="uv run pytest -q --looponfail", background=true)
```

## Then use `process`

- `process(action="list")` — what is running
- `process(action="log", id=..., lines=100)` — output so far
- `process(action="wait", id=..., timeout=30)` — block until it exits, with a bound
- `process(action="write", id=..., data="...")` — send stdin
- `process(action="kill", id=...)` — stop it

## The pattern that works

1. Start the server in the background.
2. Poll the log until it says it is listening — do not sleep and hope.
3. Do the actual work (`curl` the endpoint, run the test).
4. Kill it when you are finished.

Step 2 is the one people skip. A server that takes four seconds to bind will refuse
your first request, and the failure looks like a bug in the code you just wrote.

## Pitfalls

- **Read the log before concluding anything.** "Connection refused" usually means not
  started yet, not broken.
- **Kill what you start.** A stray dev server holds its port and the next run fails to
  bind for reasons that look unrelated.
- Background processes survive the turn. They do not survive you killing ramp, and they
  are not affected by ctrl+z — they run in their own session.
- Do not background something that needs to finish before the next step. Use a
  foreground call, or `wait` on it.
