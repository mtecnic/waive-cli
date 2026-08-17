---
name: delegating-work
description: Fan out read-only subagents, and use them to review your own work
---

# Delegating work

Use `delegate` when answering a question would mean pulling files into context that you
do not otherwise need — "where is auth handled?", "which callers pass None here?",
"what does this 400-line module actually export?". The subagent reads; only its answer
comes back. Your context stays clean.

## What a subagent is and is not

- **Read-only.** It has `read_file`, `search_files`, `list_dir`. It cannot edit, run
  commands, or delegate further.
- **Depth 1.** A subagent cannot spawn another. Do not design a plan that needs it to.
- **Three at once.** More are queued, not run.
- **Its own conversation.** It sees none of yours. Everything it needs goes in the question.

## Asking well

Ask several independent questions in one call — they run in parallel and the wall-clock
cost is one round trip, not three.

Give each subagent the whole question, not a pointer to one. "Read the plan and do step
3" fails: it has not seen the plan. Write out what you want to know and what a useful
answer looks like.

Ask for citations. `path/to/file.py:42` in the answer means you can act on it without
repeating the search yourself.

Bad: `look at the auth code`
Good: `Where is password hashing implemented, and which call sites use it? Cite
path:line for each. Say so explicitly if nothing hashes on registration.`

## Reviewing your own work

The most valuable use is not searching, it is review. After you have made a change,
delegate two reviews — **in this order, because they fail differently**:

1. **Spec compliance.** "Here is what was asked: <the request>. Here is the diff:
   <diff>. Does it do what was asked, and does it do anything that was not asked?"
2. **Code quality.** "Review this diff for correctness, error handling, and consistency
   with the surrounding code. Name concrete problems with path:line."

Run the first before the second. Code that is beautifully written and solves the wrong
problem is a worse outcome than the reverse, and a quality reviewer will not notice.

Take the findings seriously but not literally — the reviewer has not seen the
conversation and may object to something the user asked for. Where it is right, fix it
and say what changed.

## Pitfalls

- Do not delegate work you could do with one `read_file`. A subagent costs a round trip.
- Do not delegate anything that needs to *change* a file. It will fail at the call.
- Do not ask two subagents about the same files and expect consistent answers; they
  reason independently.
- If a subagent returns nothing useful, ask a narrower question rather than the same one
  again.
