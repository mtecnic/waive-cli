## What and why

<!-- What changed, and what went wrong (or was missing) that made it worth changing. -->

## Checked

- [ ] `uv run pytest tests/` passes
- [ ] `uv run ruff check ramp/ tests/ scripts/ evals/ examples/` and `uv run mypy ramp/` are clean
- [ ] `scripts/deadcode.py`, `scripts/duplication.py` and `scripts/uncalled.py` are clean
- [ ] A bug fix has a regression test that fails without the fix
- [ ] A user-visible change has a `CHANGELOG.md` entry, and the README still matches (`tests/test_readme.py`)
