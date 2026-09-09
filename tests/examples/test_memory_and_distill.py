"""examples/memory-and-distill: what ramp carries between sessions, and where it
comes from.

`ramp memory add/list/forget` need no model at all. `ramp memory distill` needs one
completion, asked without streaming, so it runs on `scripted_completer`: the CLI asks
twice -- a dry run to show you, then the same question again with `--apply` -- which
is why the same reply is queued twice.

The session being distilled is made by the README's own two commands, `ramp run` and
`ramp continue`: distillation refuses a session with fewer than four visible messages
(`MIN_MESSAGES_TO_DISTILL` in ramp/agent/distill.py), and one exchange is two.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from ramp.context.memory import PROVENANCE
from ramp.context.proposals import ProposalStore
from tests.examples.corpus import argv, assert_output, block, output, ramp_segments

#: The mechanical model's reply: one fenced JSON block, validated whole before
#: anything is written (ramp/agent/distill.py::parse_distillation).
DISTILLED = (
    "Looking at the session:\n\n```json\n"
    + json.dumps(
        {
            "facts": [{"scope": "project", "text": "Deploys only work from the staging box"}],
            "skills": [
                {
                    "action": "create",
                    "name": "deploy-runbook",
                    "description": "Deploying this project to staging and prod",
                    "body": "1. Push to staging.\n2. Watch the health check.\n3. Promote.",
                    "reason": "worked out over two sessions",
                }
            ],
        }
    )
    + "\n```\n"
)


def memory_dir(home: Path) -> Path:
    return home / "profiles" / "default" / "memory"


def test_add_list_and_forget_round_trip(  # type: ignore[no-untyped-def]
    scripted_cli, example_workspace, monkeypatch: pytest.MonkeyPatch, isolated_home: Path
) -> None:
    ws = example_workspace("memory-and-distill")
    scripted_cli("memory-and-distill", workspace=ws)
    monkeypatch.chdir(ws)

    added = CliRunner().invoke(app, argv(block("memory-and-distill", "add")))
    assert added.exit_code == 0, added.output
    assert_output(output("memory-and-distill", "add"), added.output)

    listed = CliRunner().invoke(app, argv(block("memory-and-distill", "list")))
    assert listed.exit_code == 0, listed.output
    assert_output(output("memory-and-distill", "list"), listed.output)

    forgotten = CliRunner().invoke(app, argv(block("memory-and-distill", "forget")))
    assert forgotten.exit_code == 0, forgotten.output
    assert_output(output("memory-and-distill", "forget"), forgotten.output)

    again = CliRunner().invoke(app, argv(block("memory-and-distill", "list")))
    assert "staging box" not in again.output


def test_distill_writes_provenance_and_stages_a_proposal(  # type: ignore[no-untyped-def]
    scripted_completer, example_workspace, monkeypatch: pytest.MonkeyPatch, isolated_home: Path
) -> None:
    ws = example_workspace("memory-and-distill")
    scripted_completer(
        "memory-and-distill",
        "Added the retry.",
        "Noted.",
        DISTILLED,
        DISTILLED,
        workspace=ws,
    )
    monkeypatch.chdir(ws)

    session = block("memory-and-distill", "session")
    first, second = ramp_segments(session.body)
    assert CliRunner().invoke(app, first).exit_code == 0
    assert CliRunner().invoke(app, second).exit_code == 0

    result = CliRunner().invoke(app, argv(block("memory-and-distill", "distill")))
    assert result.exit_code == 0, result.output
    assert_output(output("memory-and-distill", "distill"), result.output)

    project = (memory_dir(isolated_home) / "project.md").read_text(encoding="utf-8")
    line = next(ln for ln in project.splitlines() if "staging box" in ln)
    assert PROVENANCE.search(line), f"no `(from session …)` suffix on {line!r}"

    skills_dir = isolated_home / "profiles" / "default" / "skills"
    [proposal] = ProposalStore(skills_dir).list()
    assert proposal.name == "deploy-runbook" and proposal.action == "create"
    assert not (skills_dir / "deploy-runbook.md").exists(), "a proposal is not a skill yet"
