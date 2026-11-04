---
title: Skills
tags: [extensibility, project]
needs: [none]
tested-by: tests/examples/test_skills.py
---
# Skills

## What

A skill is a markdown file with front matter: a name, a one-line description of when
it applies, and the procedure. Waive puts the *index* — name and description — in the
frozen system prompt, and the model fetches a body with `skill(action="view")` when
it decides one applies. So a skill costs one index line per turn and its full text
only on the turns that need it.

Skills come from three places: the ones packaged with Waive, the ones in this
profile's directory (`~/.ramp/profiles/default/skills/`), and the ones a project
ships. `waive skills add` installs from a path, a repository or a URL, scanning the
files first. A session can also *propose* an edit to a skill it used; the proposal
waits in `waive skills proposals` until you review it.

This example installs a skill that ships a script, lists it, and applies a proposed
edit.

## Files

- [workspace/release-checklist/SKILL.md](workspace/release-checklist/SKILL.md) — the
  skill: five numbered steps, the last one calling its own script
- [workspace/release-checklist/scripts/tag.sh](workspace/release-checklist/scripts/tag.sh)
  — the script step 5 names. A skill that references a file it does not ship sends the
  model to run something that is not there

## Run

Install from a local path. The source is fetched into a staging directory, scanned
(`ramp/context/skill_guard.py` — prompt injection, exfiltration, destructive shell,
credential-shaped strings), shown to you, and only then copied into the profile.

```bash run id=add
waive skills add ./release-checklist --yes
```

```text output id=add
source  ./release-checklist
files SKILL.md, scripts/tag.sh
findings: no findings
✓ installed release-checklist
```

`--yes` skips the confirmation and stops on a high finding; `--force` installs past
one. Without `--yes` you get the card above and a y/n prompt per skill.

`waive skills list` takes a filter and prints where each skill came from.

```bash run id=list
waive skills list release-checklist
```

```text output id=list
matching: release-checklist
release-checklist
```

A session that used a skill and found it wrong can propose a replacement body, and
`waive memory distill` stages one from a finished session (see
[../memory-and-distill/](../memory-and-distill/)). Nothing is applied when it is
staged: proposals are invisible to the loader until you review them.

```bash run id=proposals
waive skills proposals
```

```text output id=proposals
release-checklist
patch
waive skills review <skill> shows the diff and applies it
```

Review prints the diff against the current skill and, with `--yes`, writes it.

```bash run id=review
waive skills review release-checklist --yes
```

```text output id=review
--- release-checklist (current)
+++ release-checklist (proposed)
+1. changelog
✓ wrote
```

## What to expect

`waive skills add ./release-checklist` copies the whole directory, script included, to
`~/.ramp/profiles/default/skills/release-checklist/`, and records the source in
`installed.json` so `waive skills update` can re-fetch it.

Applying a proposal writes where the skill already lives. This one was installed as a
directory, so the new body replaces
`~/.ramp/profiles/default/skills/release-checklist/SKILL.md` and the shipped
`scripts/tag.sh` beside it is untouched. A skill that is a single flat file is
rewritten in place the same way.

`waive skills discard <name>` drops a proposal instead, and leaves the skill alone.

## Variations

Install from GitHub. `owner/repo` clones the default branch; add `/sub/path` to take
one directory and `#ref` to pin a tag or commit. The scan and the card are the same;
the fetch is the only difference.

```bash doc reason=network
waive skills add owner/repo/skills/release-checklist#v2 --yes
```

Re-fetch everything installed from a remote source and show what changed:

```bash doc reason=network
waive skills update
```

Verified by `test_add_installs_from_a_local_path`, `test_list_names_the_installed_skill`,
`test_proposals_stay_out_of_the_loader_until_reviewed`,
`test_review_applies_the_proposed_body`.
