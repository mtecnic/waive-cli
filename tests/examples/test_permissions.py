"""examples/permissions, run the way its README says to run it.

The turn is the same in all three tests: one `write_file` the rules allow and one they
refuse, in a git repository so a checkpoint can be taken. `--yes` is on, which is the
point -- it answers the mode's prompts and does nothing at all to a `deny` rule.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from tests.examples.corpus import argv, assert_output, block, output
from tests.scripted import ScriptedProvider, text_turn, tool_turn

NEW_GREETING = 'def greet(name):\n    return f"hello, {name}"\n'
ANSWER = "wrote src/app.py; deps.lock was refused"


def _turn() -> tuple[bytes, bytes]:
    """The model edits the module, then rewrites the lock file it may not touch."""
    return (
        tool_turn(
            ("c1", "write_file", {"path": "src/app.py", "content": NEW_GREETING}),
            ("c2", "write_file", {"path": "deps.lock", "content": "example-lib==2.0.0\n"}),
        ),
        text_turn(ANSWER),
    )


def chdir_workspace(
    scripted_cli: Callable[..., ScriptedProvider],
    example_workspace: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
    example: str,
    *bodies: bytes,
) -> Path:
    """Build an example's workspace, queue its turns, and run from inside it.

    This unit's one copy, imported by its other three modules rather than repeated in
    each. The `chdir` is not incidental: `waive audit`, `waive checkpoints`, `waive undo`,
    `waive trust` and `waive config` have no `--dir`, so a test that stays in pytest's
    working directory reads a different project than the README does. Filed as
    `helper_requests[chdir_workspace]` for promotion into `tests/examples/conftest.py`
    if another unit wants it.
    """
    workspace = example_workspace(example)
    scripted_cli(example, *bodies, workspace=workspace)
    monkeypatch.chdir(workspace)
    return workspace


@pytest.fixture
def permissions_project(
    scripted_cli: Callable[..., ScriptedProvider],
    example_workspace: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """The example's workspace as a git repository, with the CLI pointed at it and the
    scripted turn queued."""
    return chdir_workspace(scripted_cli, example_workspace, monkeypatch, "permissions", *_turn())


def _rules(workspace: Path) -> str:
    result = CliRunner().invoke(app, argv(block("permissions", "rules")))
    assert result.exit_code == 0, result.output
    return result.output


def test_a_deny_rule_refuses_what_yes_would_have_allowed(permissions_project: Path) -> None:
    lock = permissions_project / "deps.lock"
    before = lock.read_bytes()

    printed = _rules(permissions_project)

    assert_output(output("permissions", "rules"), printed)
    assert (permissions_project / "src" / "app.py").read_text(encoding="utf-8") == NEW_GREETING
    assert lock.read_bytes() == before, "a denied write leaves the file byte-identical"


def test_audit_lists_both_decisions(permissions_project: Path) -> None:
    _rules(permissions_project)

    result = CliRunner().invoke(app, argv(block("permissions", "audit")))

    assert result.exit_code == 0, result.output
    assert_output(output("permissions", "audit"), result.output)


def test_checkpoints_then_undo_restores_the_file(permissions_project: Path) -> None:
    original = (permissions_project / "src" / "app.py").read_bytes()
    _rules(permissions_project)
    assert (permissions_project / "src" / "app.py").read_bytes() != original

    listing = CliRunner().invoke(app, argv(block("permissions", "checkpoints")))
    assert listing.exit_code == 0, listing.output
    assert_output(output("permissions", "checkpoints"), listing.output)

    undone = CliRunner().invoke(app, argv(block("permissions", "undo")))

    assert undone.exit_code == 0, undone.output
    assert_output(output("permissions", "undo"), undone.output)
    assert (permissions_project / "src" / "app.py").read_bytes() == original
