"""examples/plan-mode: what `--plan` refuses, and what `--execute` lands.

Three README lines, each run through `CliRunner` with the model scripted below the
SSE parser. The interesting assertions are about the workspace, not the text: after a
planning run `fetch.py` must be byte-identical, and after an executing run it must
carry the edit the plan asked for.

`exit_plan` ends the turn, so the executing scenario is one `exit_plan` call and then
the *execution* turn's own two bodies -- `scripts.exit_plan_call()`'s closing text
turn would be answered into the execution turn instead, and the write would never be
reached.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from tests.examples import scripts
from tests.examples.corpus import argv, assert_output, block, output

RETRIED = '''"""The fetch helper, with three attempts and a timeout."""\n'''


@pytest.fixture
def plan_mode_workspace(  # type: ignore[no-untyped-def]
    scripted_cli, example_workspace, monkeypatch: pytest.MonkeyPatch
):
    """The example materialised, with the model's turns queued, cwd in the workspace."""

    def make(*bodies: bytes) -> Path:
        ws = example_workspace("plan-mode")
        scripted_cli("plan-mode", *bodies, workspace=ws)
        monkeypatch.chdir(ws)
        return ws

    return make


def test_plan_only_writes_the_plan_file(plan_mode_workspace) -> None:  # type: ignore[no-untyped-def]
    ws = plan_mode_workspace(*scripts.plan_reply())
    before = (ws / "fetch.py").read_bytes()

    result = CliRunner().invoke(app, argv(block("plan-mode", "plan")))

    assert result.exit_code == 0, result.output
    assert_output(output("plan-mode", "plan"), result.output)
    plan = (ws / "PLAN.md").read_text(encoding="utf-8")
    assert "- [ ]" in plan, "the plan's own steps, kept verbatim"
    assert (ws / "fetch.py").read_bytes() == before
    assert sorted(p.name for p in ws.iterdir() if p.is_file()) == ["PLAN.md", "fetch.py"]


def test_a_project_write_is_refused_while_planning(plan_mode_workspace) -> None:  # type: ignore[no-untyped-def]
    ws = plan_mode_workspace(*scripts.write_then_done("fetch.py", RETRIED))
    before = (ws / "fetch.py").read_bytes()

    result = CliRunner().invoke(app, argv(block("plan-mode", "refuse")))

    assert result.exit_code == 0, result.output
    assert_output(output("plan-mode", "refuse"), result.output)
    assert (ws / "fetch.py").read_bytes() == before, "a refused write leaves the file alone"


def test_execute_lands_the_plan_and_does_the_work(plan_mode_workspace) -> None:  # type: ignore[no-untyped-def]
    submit = scripts.exit_plan_call()[0]
    ws = plan_mode_workspace(submit, *scripts.write_then_done("fetch.py", RETRIED))

    result = CliRunner().invoke(app, argv(block("plan-mode", "execute")))

    assert result.exit_code == 0, result.output
    assert_output(output("plan-mode", "execute"), result.output)
    assert (ws / "fetch.py").read_text(encoding="utf-8") == RETRIED
    plan = (ws / "PLAN.md").read_text(encoding="utf-8")
    assert plan.startswith(f"# {scripts.PLAN_TITLE}"), "PLAN.md comes from the exit_plan call"
