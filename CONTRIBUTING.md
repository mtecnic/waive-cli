# Contributing

Thanks for looking. Waive is small enough to read in a sitting and strict enough that
the tools will tell you when something drifts; this page is the short version of how
to work in it.

## Set up

```bash
./scripts/install.sh --dev      # uv venv, pytest/ruff/mypy, chromium for the browser tests
```

Or by hand: `uv sync --extra dev`, `uv run playwright install chromium`, and ripgrep on
your PATH (`search_files` is `rg --json`). Python 3.11 through 3.13; CI runs 3.11 and
3.12 because one shutdown invariant is version-dependent.

## The gates

Every change must leave all of these clean; CI runs them on both interpreters.

```bash
uv run ruff check ramp/ tests/ scripts/ evals/ examples/
uv run mypy ramp/
uv run python scripts/deadcode.py      # unreferenced symbols
uv run python scripts/duplication.py   # the same logic in two files
uv run python scripts/uncalled.py      # wired but never invoked
uv run pytest tests/                   # hermetic, random order, ~5 minutes
uv run pytest tests/ -m "not live and not browser"  # skip Chromium too
```

The three scripts exist because each failure mode shipped once. A deliberate duplicate
goes in the script's `ALLOWED` with its reason; an unexplained entry is
indistinguishable from one nobody fixed.

## How tests are written

- **Behavioural, per module.** A new mechanism gets a test that exercises what it is
  for, in the file that owns it, not a test that objects construct.
- **Hermetic and shuffled.** `-m "not live"` is the default; `pytest-randomly` reorders
  every run and prints the seed (`--randomly-seed=N` replays). Never read the wall
  clock in a test whose result depends on it; never sleep a guessed duration -- wait on
  the condition with `tests/scripted.py:until`.
- **Fakes sit below the parser.** Provider tests feed recorded SSE bytes through the
  real endpoint and the real parser (`tests/scripted.py`, `tests/fixtures/sse/`). A
  fake that yields ready-made chunk objects is how three parser bugs shipped.
- **An unraisable exception fails the test that leaked it.** A transport finalised
  after the loop closed is a named failure, not a traceback after a green run.
- **Live checks** against a real endpoint are opt-in: `RAMP_TEST_ENDPOINT=http://host:8000
  uv run pytest -m live`. Exercise loop and prompt changes live before landing them.
- **Browser checks** start Playwright Chromium. They carry the `browser` marker. CI
  installs Chromium and runs them; locally, `-m "not browser"` deselects them, and a
  missing install is a skip rather than a launch error. Argument-validation tests for
  the browser tool do not start Chromium and stay unmarked.

## Where things are decided

`ARCH.md` is the frozen design. `docs/CURRENT.md` records what is actually built, every
deliberate deviation, and the known debt -- read it before arguing with the spec, and
add an entry when you deviate. [`docs/INVARIANTS.md`](docs/INVARIANTS.md) lists the
invariants that carry scar tissue — each was a shipped bug, and code comments cite them
by number. Do not undo them.

## Commits and releases

Commit subjects say what changed and why in one line; the body carries the reasoning
and the measurement. Releases are tagged: bump `__version__` in `ramp/__init__.py`,
the `version` and `date-released` in `CITATION.cff`, move the `Unreleased` section of
`CHANGELOG.md` under the new version, then tag `vX.Y.Z`. The release workflow refuses
a tag whose version does not match the code.

## Security

Please report vulnerabilities privately; see `SECURITY.md`.
