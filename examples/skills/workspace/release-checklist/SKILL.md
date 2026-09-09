---
name: release-checklist
description: Cutting a release of this project - changelog, version bump, tag
---

# Release checklist

Use this when the task is to cut a release of this project.

1. Read `CHANGELOG.md` and move everything under `## [Unreleased]` into a new
   heading for the version being cut, dated today.
2. Set the version in `pyproject.toml` to match that heading.
3. Run the test suite. Stop here and report if anything fails.
4. Commit those two files with the message `release <version>`.
5. Run `sh scripts/tag.sh <version>` to tag the commit.

The tag is never pushed from here. Pushing is the step a person does, after
reading what the tag points at.
