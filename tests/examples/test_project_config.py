"""examples/project-config: the trust gate, command by command.

The five commands run in one process against one isolated home, in the README's
order, because that is the state machine being documented -- untrusted, shown,
granted, used, revoked. Each test drives the block it names and asserts the side
effect the prose claims, not only the printed line.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from ramp.context.skills import SkillManager
from tests.examples import scripts
from tests.examples.corpus import argv, assert_output, block, output
from tests.examples.test_permissions import chdir_workspace
from tests.scripted import ScriptedProvider, text_turn

ANSWER = "run make check, bump the version, tag it"
SENTINEL = ".ramp-hook-ran"


@pytest.fixture
def project(
    scripted_cli: Callable[..., ScriptedProvider],
    example_workspace: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """The example's workspace, with two identical scripted answers queued: the
    README runs the same prompt before and after the grant."""
    return chdir_workspace(
        scripted_cli,
        example_workspace,
        monkeypatch,
        "project-config",
        text_turn(ANSWER),
        text_turn(ANSWER),
    )


def _invoke(name: str) -> str:
    result = CliRunner().invoke(app, argv(block("project-config", name)))
    assert result.exit_code == 0, result.output
    return result.output


def test_an_untrusted_project_says_what_it_skipped(project: Path) -> None:
    printed = _invoke("untrusted")

    assert_output(output("project-config", "untrusted"), printed)
    assert not (project / SENTINEL).exists(), "an untrusted hook must not run"


def test_trust_show_lists_the_gated_parts(project: Path) -> None:
    printed = _invoke("show")

    assert_output(output("project-config", "show"), printed)
    assert "sha256:" in printed, "the digest is what the grant is recorded against"
    assert not (project / SENTINEL).exists(), "--show answers nothing"


def test_granting_trust_runs_the_hook(project: Path) -> None:
    _invoke("untrusted")

    assert_output(output("project-config", "trust"), _invoke("trust"))
    hooked = _invoke("hooked")

    assert_output(output("project-config", "hooked"), hooked)
    assert "not trusted" not in hooked
    assert (project / SENTINEL).exists(), "the session_start hook ran this time"


def test_revoking_forgets_the_grant(project: Path, isolated_home: Path) -> None:
    _invoke("trust")
    assert (isolated_home / "trusted.yaml").is_file()

    assert_output(output("project-config", "revoke"), _invoke("revoke"))

    assert "wants to" in _invoke("show")
    assert "not trusted" in _invoke("show")


def test_both_shipped_skills_parse_from_the_directories_the_grant_names(project: Path) -> None:
    """`waive trust --show` prints two `skills from:` lines; this is the other half of
    that claim -- that each directory holds a file ramp actually reads as a skill.

    Asserted here because nothing else does: the corpus guard globs `SKILL.md`, and
    these two are flat files, which `parse_skill` accepts only when the frontmatter
    declares a `name` or a `description`. Dropping either key turns the file into
    ordinary markdown that is indexed by nothing and reported by no one.
    """
    manager = SkillManager([project / ".ramp" / "skills", project / "team-skills"])

    skills = {skill.name: skill for skill in manager.load()}

    assert set(skills) == {"deploy", "release-notes"}
    for name, skill in skills.items():
        assert skill.description.strip(), f"{name} would be indexed with no description"
        assert skill.content.strip(), f"{name} has no body for `skill(action=view)` to return"


def test_init_writes_the_last_fenced_block(
    scripted_cli: Callable[..., ScriptedProvider],
    example_workspace: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = chdir_workspace(
        scripted_cli, example_workspace, monkeypatch, "project-config", *scripts.init_reply()
    )

    printed = _invoke("init")

    assert_output(output("project-config", "init"), printed)
    written = (workspace / "AGENTS.md").read_text(encoding="utf-8")
    assert written.startswith("# Agents"), written
    assert "```" not in written, "the fence is the wrapper, not part of the file"
