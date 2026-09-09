---
name: deploy
description: How this project cuts a release, in the order the steps have to happen
---

# Deploy

Use this when the task is to cut a release, ship a change, or tag a version.

1. Run `make check`. Stop and report if it fails; a release from a red tree is the
   thing this checklist exists to prevent.
2. Move the version in `pyproject.toml` to the next patch number.
3. Write the change under `## [Unreleased]` in `CHANGELOG.md` and retitle that heading
   with the new version and today's date.
4. Commit, then tag `v<version>` on that commit.
5. Report the tag name and the commit it points at. Pushing is a person's decision.
