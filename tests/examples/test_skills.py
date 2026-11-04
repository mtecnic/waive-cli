"""examples/skills: installing a skill from a path, and reviewing a proposed edit.

Every command here is the README's own line, run through `CliRunner` against an
isolated `RAMP_HOME`. No model is needed: `waive skills add` and `waive skills
proposals` are config work (`_installer()` in ramp/cli/main.py builds an Installer
without a Runtime), and `waive skills list` and `review` boot a Runtime whose only
provider is the scripted `test` endpoint that never gets asked anything.

The proposal a real session would leave behind is staged directly through
`ProposalStore.stage` -- the same call `Runtime.distill_session` makes -- so the
review step runs without a completion. examples/memory-and-distill covers the path
that produces one.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from ramp.context.proposals import ProposalStore
from ramp.context.skills import SkillManager
from tests.examples.corpus import argv, assert_output, block, output

#: What a session that used the skill proposed: the changelog before the tag.
PROPOSED_BODY = "1. changelog\n2. bump the version\n3. test\n4. commit\n5. tag"


def skills_dir(home: Path) -> Path:
    return home / "profiles" / "default" / "skills"


def stage_proposal(home: Path) -> None:
    ProposalStore(skills_dir(home)).stage(
        name="release-checklist",
        description="Cutting a release of this project - changelog, version bump, tag",
        body=PROPOSED_BODY,
        action="patch",
        reason="the changelog moved after the tag",
        session_id="abcdef1234567890",
    )


@pytest.fixture
def skills_workspace(  # type: ignore[no-untyped-def]
    scripted_cli, example_workspace, monkeypatch: pytest.MonkeyPatch
):
    """The example's `workspace/` as the current directory -- `./release-checklist`
    in the README is relative to wherever you are standing."""

    def make() -> Path:
        ws = example_workspace("skills")
        scripted_cli("skills", workspace=ws)
        monkeypatch.chdir(ws)
        return ws

    return make


def test_add_installs_from_a_local_path(skills_workspace, isolated_home: Path) -> None:  # type: ignore[no-untyped-def]
    skills_workspace()
    result = CliRunner().invoke(app, argv(block("skills", "add")))

    assert result.exit_code == 0, result.output
    assert_output(output("skills", "add"), result.output)
    installed = skills_dir(isolated_home) / "release-checklist"
    assert (installed / "SKILL.md").is_file()
    assert (installed / "scripts" / "tag.sh").is_file(), "the script the skill names travels with it"
    assert (skills_dir(isolated_home) / "installed.json").is_file()


def test_list_names_the_installed_skill(skills_workspace, isolated_home: Path) -> None:  # type: ignore[no-untyped-def]
    skills_workspace()
    assert CliRunner().invoke(app, argv(block("skills", "add"))).exit_code == 0

    result = CliRunner().invoke(app, argv(block("skills", "list")))
    assert result.exit_code == 0, result.output
    assert_output(output("skills", "list"), result.output)
    loaded = SkillManager([skills_dir(isolated_home)]).load()
    assert [s.name for s in loaded] == ["release-checklist"]


def test_proposals_stay_out_of_the_loader_until_reviewed(
    skills_workspace, isolated_home: Path
) -> None:  # type: ignore[no-untyped-def]
    skills_workspace()
    assert CliRunner().invoke(app, argv(block("skills", "add"))).exit_code == 0
    stage_proposal(isolated_home)

    result = CliRunner().invoke(app, argv(block("skills", "proposals")))
    assert result.exit_code == 0, result.output
    assert_output(output("skills", "proposals"), result.output)

    loaded = SkillManager([skills_dir(isolated_home)]).load()
    assert [s.name for s in loaded] == ["release-checklist"]
    assert "changelog" not in (loaded[0].content or ""), "a staged proposal is not applied"


def test_review_applies_the_proposed_body(skills_workspace, isolated_home: Path) -> None:  # type: ignore[no-untyped-def]
    skills_workspace()
    assert CliRunner().invoke(app, argv(block("skills", "add"))).exit_code == 0
    stage_proposal(isolated_home)

    result = CliRunner().invoke(app, argv(block("skills", "review")))
    assert result.exit_code == 0, result.output
    assert_output(output("skills", "review"), result.output)
    assert ProposalStore(skills_dir(isolated_home)).list() == []

    # The proposal is written where the skill lives. It used to write a flat
    # `release-checklist.md` beside the installed directory, which left the directory
    # holding the old text and gave the loader one name twice.
    installed = skills_dir(isolated_home) / "release-checklist"
    assert "1. changelog" in (installed / "SKILL.md").read_text(encoding="utf-8")
    assert not (skills_dir(isolated_home) / "release-checklist.md").exists()
    [loaded] = SkillManager([skills_dir(isolated_home)]).load()
    assert loaded.path == installed / "SKILL.md"
    assert (installed / "scripts" / "tag.sh").is_file(), "the bundled script survives"

