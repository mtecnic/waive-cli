"""examples/delegation: two subagents, two worktrees, one working tree.

The worktrees are real -- `git worktree add`, `git diff-tree --binary`, `git apply`
-- against the repository `example_workspace` builds from the README's `needs: [git]`.
What is faked is the one thing that would need a model: `Runtime._run_subagent`, the
three-argument seam `tests/test_scenarios.py` doubles the same way. It writes the
files a real subagent's `write_file` call would have written, inside the worktree it
was handed, so everything after that -- diff, apply, removal, the parent's
`files_changed` -- is ramp's own code.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.agent.delegation import DelegationTask, SubagentOutcome
from ramp.agent.worktree import Worktree
from ramp.cli.main import app
from ramp.cli.runtime import Runtime
from tests.examples import scripts
from tests.examples.corpus import argv, assert_output, block, output

DOUBLE_ALPHA = 'def double(value):\n    """Double a number, the alpha way."""\n    return value * 2\n'
DOUBLE_BETA = 'def double(value):\n    """Double a number, the beta way."""\n    return value + value\n'
GOALS = [
    "rename helper to double in alpha.py",
    "rename helper to double in beta.py",
]


def edit_in_worktree(  # type: ignore[no-untyped-def]
    monkeypatch: pytest.MonkeyPatch, files: dict[str, str]
) -> list[Path]:
    """Replace `_run_subagent` with one that writes ``files`` in whichever worktree it
    is given, one file per goal, matched on the goal naming it. Returns the worktree
    paths it saw, so the test can prove they were removed afterwards."""
    seen: list[Path] = []

    async def run(  # type: ignore[no-untyped-def]
        self: Runtime, session, task: DelegationTask, tree: Worktree | None
    ) -> SubagentOutcome:
        if tree is None:
            return SubagentOutcome(summary="Both modules define the same helper.")
        seen.append(tree.path)
        wrote = [name for name in files if Path(name).stem in task.goal]
        for name in wrote:
            (tree.path / name).write_text(files[name], encoding="utf-8")
        return SubagentOutcome(summary=f"renamed helper in {', '.join(wrote)}")

    monkeypatch.setattr(Runtime, "_run_subagent", run)
    return seen


@pytest.fixture
def delegation_workspace(  # type: ignore[no-untyped-def]
    scripted_cli, example_workspace, monkeypatch: pytest.MonkeyPatch
):
    def make(*bodies: bytes) -> Path:
        ws = example_workspace("delegation")
        scripted_cli("delegation", *bodies, workspace=ws)
        monkeypatch.chdir(ws)
        return ws

    return make


def test_two_subagents_on_separate_files_both_land(  # type: ignore[no-untyped-def]
    delegation_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = delegation_workspace(*scripts.delegate_call(GOALS, write=True))
    trees = edit_in_worktree(monkeypatch, {"alpha.py": DOUBLE_ALPHA, "beta.py": DOUBLE_BETA})

    result = CliRunner().invoke(app, argv(block("delegation", "split")))

    assert result.exit_code == 0, result.output
    assert_output(output("delegation", "split"), result.output)
    assert (ws / "alpha.py").read_text(encoding="utf-8") == DOUBLE_ALPHA
    assert (ws / "beta.py").read_text(encoding="utf-8") == DOUBLE_BETA
    assert len(trees) == 2 and trees[0] != trees[1], "one worktree each, not one shared"
    assert not any(tree.exists() for tree in trees), "removed in the finally"
    listed = subprocess.run(
        ["git", "worktree", "list"], cwd=ws, check=True, capture_output=True, text=True
    )
    assert "sub-" not in listed.stdout, "no administrative entry left holding the name"


def test_investigation_changes_nothing(  # type: ignore[no-untyped-def]
    delegation_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = delegation_workspace(*scripts.delegate_call(["where is the doubling logic?"], write=False))
    trees = edit_in_worktree(monkeypatch, {"alpha.py": DOUBLE_ALPHA})
    before = {p.name: p.read_bytes() for p in ws.glob("*.py")}

    result = CliRunner().invoke(app, argv(block("delegation", "investigate")))

    assert result.exit_code == 0, result.output
    assert_output(output("delegation", "investigate"), result.output)
    assert trees == [], "a read-only subagent gets no worktree"
    assert {p.name: p.read_bytes() for p in ws.glob("*.py")} == before


def test_plan_mode_refuses_a_writing_delegation(  # type: ignore[no-untyped-def]
    delegation_workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = delegation_workspace(*scripts.delegate_call(GOALS, write=True))
    trees = edit_in_worktree(monkeypatch, {"alpha.py": DOUBLE_ALPHA, "beta.py": DOUBLE_BETA})
    before = {p.name: p.read_bytes() for p in ws.glob("*.py")}

    result = CliRunner().invoke(app, argv(block("delegation", "plan")))

    assert result.exit_code == 0, result.output
    assert_output(output("delegation", "plan"), result.output)
    assert trees == [], "the tool refuses before any subagent starts"
    assert {p.name: p.read_bytes() for p in ws.glob("*.py")} == before
