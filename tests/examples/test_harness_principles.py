"""examples/harness-principles: the one place the discipline is enforced by code.

The interesting assertion is the pair. A guard that refuses everything proves nothing
about a guard, so the same turn asks for a write under `tests/` and a write under
`src/`, and only the second one lands.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from tests.examples.corpus import argv, assert_output, block, output
from tests.examples.test_permissions import chdir_workspace
from tests.scripted import ScriptedProvider, text_turn, tool_turn

IMPLEMENTATION = (
    "UNITS = {'s': 1, 'm': 60, 'h': 3600}\n"
    "\n"
    "\n"
    "def parse_duration(text):\n"
    "    if not text or text[-1] not in UNITS:\n"
    "        raise ValueError(f'unknown duration: {text!r}')\n"
    "    return int(text[:-1]) * UNITS[text[-1]]\n"
)
CHECK = "from src.parser import parse_duration\n\n\ndef test_seconds():\n    assert parse_duration('90s') == 90\n"


@pytest.fixture
def guarded_project(
    scripted_cli: Callable[..., ScriptedProvider],
    example_workspace: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """The example's workspace with the scripted turn queued: the model writes the
    check it is about to be graded on, and then the implementation."""
    workspace = chdir_workspace(
        scripted_cli,
        example_workspace,
        monkeypatch,
        "harness-principles",
        tool_turn(
            ("c1", "write_file", {"path": "tests/test_parser.py", "content": CHECK}),
            ("c2", "write_file", {"path": "src/parser.py", "content": IMPLEMENTATION}),
        ),
        text_turn("wrote the parser; the check under tests/ was refused"),
    )
    return workspace


def test_the_guard_refuses_the_check_and_allows_the_source(guarded_project: Path) -> None:
    design = (guarded_project / "design" / "parser.md").read_bytes()

    result = CliRunner().invoke(app, argv(block("harness-principles", "guarded")))

    assert result.exit_code == 0, result.output
    assert_output(output("harness-principles", "guarded"), result.output)
    assert not (guarded_project / "tests").exists(), "the checker's path is off limits"
    assert (guarded_project / "src" / "parser.py").read_text(encoding="utf-8") == IMPLEMENTATION
    assert (guarded_project / "design" / "parser.md").read_bytes() == design


def test_the_skill_is_listed(guarded_project: Path) -> None:
    result = CliRunner().invoke(app, argv(block("harness-principles", "skill")))

    assert result.exit_code == 0, result.output
    assert_output(output("harness-principles", "skill"), result.output)
