---
name: release-notes
description: The wording this team uses in CHANGELOG entries, with the shape of a line
---

# Release notes

Use this when writing a `CHANGELOG.md` entry.

One line per change, present tense, naming what a reader would notice:

    - `waive audit --denied` now lists hook blocks alongside permission refusals.

Not "improved error handling" -- say which error, and what happens now instead.
Group the lines under `### Added`, `### Changed`, `### Fixed`; drop a heading that
would be empty rather than writing "none".
