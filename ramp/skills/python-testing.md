---
name: python-testing
description: Conventions for writing and running Python tests with pytest
triggers: pytest, test, testing, fixture, coverage, assert
---

Write tests that exercise behaviour, not construction. A test asserting an object
was created proves nothing about whether it works.

- One assertion subject per test; name the test after the behaviour it pins.
- Prefer `pytest.mark.parametrize` over loops inside a test, so a failure names the
  case that failed.
- Use `tmp_path` for anything touching the filesystem. Never write to the repo or
  to `$HOME` from a test.
- For async tests, the project sets `asyncio_mode = "auto"`, so no decorator is
  needed.
- Run one file with `uv run pytest tests/test_x.py -q`, one test with `::test_name`.
- When fixing a bug, add the failing test first and watch it fail. A test that
  passes before the fix is testing something else.
