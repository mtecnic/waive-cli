---
name: external-side-effects
description: Before an action that leaves this machine and cannot be undone
triggers: send, post, publish, deploy, email, payment, charge, delete, notify
---

# Actions that leave the machine

`waive undo` restores files from a checkpoint. It cannot unsend an email, un-merge a PR,
un-charge a card, or bring back a dropped table. Everything in this skill is about the
gap between what the workspace can reverse and what it cannot.

## When to use this

Before the *first* call in a turn that does any of these:

- **Sends or publishes** — email, Slack, SMS, a tweet, a webhook POST, a package release.
- **Moves money** — any payment, refund, subscription or transfer API.
- **Changes something other people use** — a deploy, a DNS record, a merged PR, a
  feature flag in production, a rotated credential.
- **Deletes what is not in git** — a database row, an S3 object, a cloud resource, a
  branch on the remote, anything in a volume rather than the tree.

Not for: editing files, running tests, local builds, reading anything. Those are
checkpointed and reversible, and asking about them is the noise that makes a real
question easy to skip past.

## Prerequisites

Know which of these you are in before acting:

```bash
waive config | grep -A2 '^permission:'   # auto = nobody is going to be asked
```

In `auto` mode no permission prompt will reach a human. That does not make an
irreversible action approved — it means the check has to be yours.

## Steps

1. **Say what will happen, in one line, before the call.** Name the target and the
   scale: `posting to #eng-releases (42 members)`, not `sending a notification`. The
   number is the part that gets a mistake caught.

2. **Prefer the reversible form of the same act.** Nearly every one has one:

   | instead of | do |
   |---|---|
   | `git push` | push to a branch, open a PR |
   | merging | leave the PR open and say it is ready |
   | sending to a list | send one to the user first |
   | `DROP`/`DELETE` | `SELECT` the same `WHERE` and report the count |
   | deploying | deploy to staging, or `--dry-run` |
   | deleting a resource | rename or tag it, delete next session |

3. **Do the dry run when one exists, and read it.** `--dry-run`, `--check`,
   `--confirm=false`, `-n`. A dry run you did not read is a step you skipped.

4. **Ask, with `ask_user`, when the action is irreversible *and* the request did not
   name it.** "Fix the failing test" does not authorise a push. "Push the fix" does.
   If nobody can answer (headless), stop at the reversible step and say what remains —
   an unpushed commit is a finished job with a note on it; an unwanted push is not.

5. **One at a time, the first time.** If the loop will send fifty, send one, verify it
   arrived as intended, then send the rest. A malformed template is cheap once.

## Verification

After the act, confirm from the *other* side rather than from the exit code:

```bash
gh pr view --json state,mergedAt      # not "the push printed no error"
gh run list --limit 1                 # the deploy actually started
```

A zero exit says the request was accepted, not that the right thing happened.

## Pitfalls

- **Retrying a send is not idempotent.** A timeout often means delivered-but-slow. Check
  whether it arrived before sending again; the second email is worse than the first
  failure.
- **`--dry-run` is not universal, and some tools accept the flag and ignore it.** If the
  output looks identical to a real run, assume it was one.
- **A `WHERE` clause that matches more than you think.** Run the `SELECT` first. `DELETE
  FROM x WHERE id IN (...)` with a stale id list deletes the wrong rows silently.
- **`git push --force` on a shared branch** destroys other people's commits, and the
  reflog that could recover them is on *their* machine, not yours.
- **Scheduled work runs unattended.** A `waive cron` job that sends is an irreversible
  action with nobody watching; get it approved once, interactively, before it is a job.
- **Secrets in an outbound payload.** Whatever you post is now in someone else's logs.
  ramp refuses to *read* a secrets file, which does not stop a key pasted into a webhook
  body from leaving.
- **"It is only staging" is a claim, not a fact.** Check the target the config actually
  resolves to. A staging deploy pointed at the production database is the classic form.
