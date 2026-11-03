"""examples/memory-and-distill: what ramp carries between sessions, and where it
comes from.

`waive memory add/list/forget` need no model at all. `waive memory distill` needs a
completion asked *without* streaming, so the whole module runs on
`scripted_completer`, which answers both shapes off one queue: a streamed request
(`waive run`, `waive continue`) becomes a text turn through the real SSE parser, a
plain one is served as `choices[0].message.content`. That is what lets a single
fixture carry a topic whose README mixes the two.

The session being distilled is made by the README's own two commands: distillation
refuses a session with fewer than four visible messages
(`MIN_MESSAGES_TO_DISTILL` in ramp/agent/distill.py), and one exchange is two.

`--apply` asks the same question twice -- a dry run to show you, then again to
write -- which is why the reply is queued twice for it and once for `--dry-run`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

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

#: The two turns the README's `session` block spends before distillation.
SESSION_TURNS = ("Added the retry.", "Noted.")
#: The eight characters of session id `ramp memory add` writes into a distilled line.
SESSION_ID = re.compile(r"from session ([0-9a-f]{8})")


def memory_dir(home: Path) -> Path:
    return home / "profiles" / "default" / "memory"


def skills_dir(home: Path) -> Path:
    return home / "profiles" / "default" / "skills"


def run_the_session_block() -> None:
    """Both commands of the README's `session` block, as the corpus reads them."""
    for command in ramp_segments(block("memory-and-distill", "session").body):
        result = CliRunner().invoke(app, command)
        assert result.exit_code == 0, result.output


@pytest.fixture
def memory_and_distill_workspace(  # type: ignore[no-untyped-def]
    scripted_completer, example_workspace, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., tuple[Path, list[dict[str, Any]]]]:
    """`make(*answers)` -> the workspace and the request payloads the model saw.

    The process is left standing in the workspace, so the README's bare `waive ...`
    lines run exactly as written -- none of them passes `-C`.
    """

    def make(*answers: str) -> tuple[Path, list[dict[str, Any]]]:
        ws = example_workspace("memory-and-distill")
        seen = scripted_completer("memory-and-distill", *answers, workspace=ws)
        monkeypatch.chdir(ws)
        return ws, seen

    return make


def test_add_list_and_forget_round_trip(memory_and_distill_workspace) -> None:  # type: ignore[no-untyped-def]
    memory_and_distill_workspace()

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
    memory_and_distill_workspace, isolated_home: Path
) -> None:
    memory_and_distill_workspace(*SESSION_TURNS, DISTILLED, DISTILLED)
    run_the_session_block()

    result = CliRunner().invoke(app, argv(block("memory-and-distill", "distill")))
    assert result.exit_code == 0, result.output
    assert_output(output("memory-and-distill", "distill"), result.output)

    project = (memory_dir(isolated_home) / "project.md").read_text(encoding="utf-8")
    line = next(ln for ln in project.splitlines() if "staging box" in ln)
    assert PROVENANCE.search(line), f"no `(from session …)` suffix on {line!r}"

    [proposal] = ProposalStore(skills_dir(isolated_home)).list()
    assert proposal.name == "deploy-runbook" and proposal.action == "create"
    assert not (skills_dir(isolated_home) / "deploy-runbook.md").exists(), (
        "a proposal is not a skill yet"
    )


def test_dry_run_prints_the_same_facts_and_writes_nothing(  # type: ignore[no-untyped-def]
    memory_and_distill_workspace, isolated_home: Path
) -> None:
    """The README's claim about `--dry-run`: one completion, and no side effects."""
    _ws, seen = memory_and_distill_workspace(*SESSION_TURNS, DISTILLED)
    run_the_session_block()
    before = len(seen)

    result = CliRunner().invoke(app, argv(block("memory-and-distill", "dry-run")))

    assert result.exit_code == 0, result.output
    assert_output(output("memory-and-distill", "dry-run"), result.output)
    asked = seen[before:]
    assert [p.get("stream") for p in asked] == [False], "one completion, and not streamed"
    assert "remembered" not in result.output, "the ✓ line is what --apply adds"
    assert not (memory_dir(isolated_home) / "project.md").exists()
    assert ProposalStore(skills_dir(isolated_home)).list() == []


def test_forget_drops_a_whole_session_by_its_provenance(  # type: ignore[no-untyped-def]
    memory_and_distill_workspace, isolated_home: Path
) -> None:
    """The provenance suffix earning its keep: `forget` takes a substring, and the
    substring every line of one distillation shares is its session id."""
    memory_and_distill_workspace(*SESSION_TURNS, DISTILLED, DISTILLED)
    run_the_session_block()
    assert CliRunner().invoke(app, argv(block("memory-and-distill", "distill"))).exit_code == 0

    project = memory_dir(isolated_home) / "project.md"
    match = SESSION_ID.search(project.read_text(encoding="utf-8"))
    assert match, "no provenance to forget by"

    result = CliRunner().invoke(
        app, argv(block("memory-and-distill", "forget-session"), SESSION=match.group(1))
    )

    assert result.exit_code == 0, result.output
    assert_output(output("memory-and-distill", "forget-session"), result.output)
    assert "staging box" not in project.read_text(encoding="utf-8")
