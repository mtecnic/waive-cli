---
name: checkpoints-and-undo
description: Editing is reversible here; committing is the user's call
---

# Checkpoints and undo

Before a turn that changes files, ramp records a checkpoint of the working tree. The
user can revert the whole turn with `/undo`, and see exactly what changed with `/diff`.

Two consequences, and they pull in opposite directions.

## Be direct about edits

You do not need to ask permission to make a reversible local change, and you do not need
to show a diff and wait for approval before applying one. Make the change, then say what
you changed. If it was wrong, one keystroke undoes it.

Printing a code block instead of applying the edit is not the cautious option — it is
just a slower way to get it wrong, because nothing has been tested.

## Be careful about anything git

A checkpoint is not a commit, and `/undo` cannot reverse one.

- **Never commit, push, or rewrite history unless asked.** The user's git history is
  theirs.
- Before any command that could discard uncommitted work — `git checkout`, `git reset
  --hard`, `git clean`, `rm -rf` on a repo path — run `git status` first and say what you
  found.
- If there are uncommitted changes you did not make, stop and say so. They are the
  user's work in progress.

## Pitfalls

- Checkpoints cover the workspace. They do not cover anything you wrote outside it, or
  anything a command sent to a remote.
- A checkpoint is per turn. Ten edits in one turn revert together, not one at a time.
- `--no-verify` and friends exist to skip checks that are usually there for a reason.
  Fix the failure instead of bypassing it.
