---
name: structuring-commits
description: Slice finished work into reviewable commits when asked to commit
---

# Structuring commits

The user asked you to commit. The rule from checkpoints-and-undo still stands — never
commit, push, or rewrite history *unasked* — this skill is about doing a good job once
asked. The failure it prevents is the one-commit dump: a day of work as `git add -A`
plus "changes", which nobody can review, bisect, or revert in parts.

## Survey before you stage

```
git status --porcelain
git diff --stat
```

If there are uncommitted changes you did not make, stop and say so — they are the
user's, and sweeping them into your commit is how unrelated work gets published under
your message. Ask whether to include them (or commit only your own files).

## One logical change per commit

Partition the changed files by *why* they changed, not where they live. A good
partition test: could someone revert this commit alone and get a working tree that
simply lacks that one change? Typical seams:

- A refactor or rename that enabled the real change → its own commit, first.
- The behaviour change itself, with its tests. Tests ride with the code they test —
  a tests-only commit that follows the change it verifies proves nothing on its own.
- Mechanical fallout (regenerated files, lockfiles, formatting) → separate, labelled
  as mechanical so a reviewer knows not to read it line by line.
- Docs that describe the change ride with it; unrelated doc fixes do not.

Stage each group by naming files explicitly — `git add path/a.py path/b.py` — never
`git add -A`, which stages whatever else happens to be lying around. When one file
holds two unrelated changes, say so rather than reaching for `git add -p`: interactive
staging has no tty here and will hang.

## Messages

First line ≤ 72 characters, imperative, saying what the change does — the diff already
shows how. If the repo has a convention (look at `git log --oneline -10`), match it.
A body is for the *why*: the bug it fixes, the constraint that forced this shape, the
measurement that justified it. No body is better than a body restating the diff.

## Verify, then stop

Between commits, the tree still has the remaining unstaged work — run the checks that
must pass on what each commit contains, not on the final tree, if the user asked for a
bisectable history; otherwise checking the final state once is fine. After the last
commit, `git status` should be clean or contain only what you deliberately left out —
say which. Do not push unless the user asked for that too.
