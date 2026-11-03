---
title: Archive
tags: [automation, security]
needs: [git]
tested-by: tests/examples/test_archive.py
---
# Archive

## What

`waive archive` mirrors conversations into a git repository you own: one append-only
JSONL file per session, under `sessions/<profile>/<YYYY>/<MM>/`. Append-only and
partitioned by date for a reason -- rewriting each file every sync would rewrite every
git blob and grow the repository superlinearly, and a working directory is unbounded,
is not a safe filename, and moves.

It is off by default and stays local until both `archive.remote` and `archive.push`
are set. That is not caution for its own sake: the archive holds everything Waive saw --
files it read, terminal output, anything you pasted -- and it is not encrypted. The
secret scan warns about credential-shaped strings and writes its report into the
profile directory rather than into the repository, because a file naming where every
credential is, inside the repository you may one day publish, is worse than the leak.

## Files

- [home/config.yaml](home/config.yaml) -- archiving on, local-only, `auto` turned off
  so the sync below is the thing doing the work

```yaml file=home/config.yaml
# Conversations mirrored into a git repo you own. Off by default; this turns it on.
archive:
  enabled: true

  # advanced keeps everything -- reasoning traces, tool calls, token counts, the
  # messages compaction hid, and the subagents' own transcripts. simple keeps the
  # conversation the way you would read it back.
  detail: advanced

  # Kept out of the profile directory: this is a git repo you push and back up, and
  # several profiles may point at one archive.
  path: ~/archives/ramp

  # A git remote, or empty for local-only. A local bare repository is a valid remote.
  # Pushing needs this AND push: true, because committing locally is cheap and
  # reversible while pushing is neither.
  remote: ""
  push: false
  branch: main

  # The default is true: export when a session opens and again when it closes. It is
  # off here so that `waive archive sync` in the README has something left to do.
  auto: false

  # Report credential-shaped strings in what is being archived. A sieve, not a
  # boundary: it never blocks a commit and never edits a message.
  scan_secrets: true
```

## Run

Anything that talks to a model leaves a session behind. This one is the material the
rest of the example archives:

```bash run id=chat
waive run --quiet "Summarise the changes on this branch."
```

```text output id=chat
Two files changed: the parser and its test.
```

The scan reads what is *waiting* to be archived, before it is written anywhere. It
prints a masked excerpt per finding and never blocks the commit:

```bash run id=scan
waive archive scan
```

```text output id=scan
✓ nothing obvious in 1 pending session(s)
```

`sync` appends the pending messages, then commits. Appending comes first and the
cursor moves second: the other order loses messages permanently and silently.

```bash run id=sync
waive archive sync
```

```text output id=sync
✓ 1 session · 2 messages · commit
```

Two messages out of one `waive run`: the prompt and the answer. The commit's short hash
follows `commit` on the same line. The `output` blocks here are the command's real
lines, checked in order; a line of `…` stands for a line the block does not check, and
a line stops early where the value moves -- a hash, a path.

```bash run id=status
waive archive status
```

```text output id=status
 archiving  on
 detail     advanced
…
 repo       yes
 branch     main
 remote     (local only)
 push       no
…
 pending    0 messages
```

The two elided rows are `path`, wherever `archive.path` points, and `head`, the short
hash of the commit `sync` has just made.

## What to expect

- **One file per session**, at `sessions/default/<year>/<month>/<session-id>.jsonl`.
  Its first line describes the session; every line after it is one message.
- **The commit subject counts what went in** -- `archive: 1 session, 2 messages` for
  the run above -- and the body lists each session by id and title. Titles are
  model-generated and reach git as argv, never through a shell.
- **The archive does not touch your git identity.** `user.name` and `user.email` come
  from `archive.author` as `git -c` flags on each invocation.
- **A push failure is never fatal.** The commit stays local, the failure is printed,
  and the next sync retries it. There is no `--force` and no automatic rebase.
- **A remote can be a local path.** `archive.remote: /srv/backups/ramp-archive.git`
  with `push: true` pushes into a bare repository on the same machine, which is the
  cheapest way to check the wiring before pointing it at a host.
- **Sync is safe to re-run.** With nothing pending it prints `archive is up to date`
  and makes no commit.

## Variations

`waive archive init` creates the repository, and with `--create` (the default) asks
`gh` to make a private GitHub repo for it. Waive never handles the credential -- `gh`
owns it -- so this needs the network and a logged-in `gh`:

```bash doc reason=network
waive archive init --remote https://github.com/you/ramp-archive.git --no-create
```

`detail simple` keeps the conversation and drops the reasoning traces, tool calls and
token counts. `waive archive off` stops the mirroring without deleting anything.

```bash doc reason=illustrative
waive archive detail simple
```

Verified by `test_a_conversation_is_archived_as_one_jsonl_file`,
`test_the_scan_reports_what_is_pending_before_it_is_written`,
`test_status_reports_the_repository_and_an_empty_queue`,
`test_a_local_bare_remote_receives_the_commit`.
