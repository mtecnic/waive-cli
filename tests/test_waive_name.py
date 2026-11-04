"""ramp is Waive on the surface: the command, the messages, the agent's own name.

The names on disk -- `~/.ramp`, `RAMP_*`, `.ramp.yaml`, the `ramp` package -- stay, so
existing installs keep working; this pins the surface, not them."""

from __future__ import annotations

import re
import subprocess
import sys
import tokenize
from pathlib import Path

from typer.main import get_command
from typer.testing import CliRunner

from ramp.cli.main import app
from ramp.context.prompt import IDENTITY_SECTION

ROOT = Path(__file__).parent.parent


def test_the_command_is_waive() -> None:
    result = CliRunner().invoke(app, ["--version"])
    assert result.output.strip().startswith("waive ")
    assert get_command(app).name == "waive"


def test_both_entry_points_exist() -> None:
    import tomllib

    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts["waive"] == scripts["ramp"] == "ramp.cli.main:entry"


def test_the_agent_calls_itself_waive() -> None:
    assert IDENTITY_SECTION.startswith("You are Waive,")


def test_no_message_tells_the_user_to_type_ramp() -> None:
    """Every `waive <subcommand>` in a string the program can show now says `waive`."""
    subs = "|".join(re.escape(n) for n in get_command(app).commands)  # type: ignore[attr-defined]
    stale = re.compile(rf"(?<![\w./-])ramp (?:{subs})\b")
    found: list[str] = []
    for path in (ROOT / "ramp").rglob("*.py"):
        with path.open(encoding="utf-8") as handle:
            for token in tokenize.generate_tokens(handle.readline):
                if token.type == tokenize.STRING and stale.search(token.string):
                    found.append(f"{path.relative_to(ROOT)}:{token.start[0]}")
    assert not found, found


def test_the_docs_say_waive() -> None:
    subs = "|".join(re.escape(n) for n in get_command(app).commands)  # type: ignore[attr-defined]
    stale = re.compile(rf"(?<![\w./-])ramp (?:{subs})\b")
    docs = [ROOT / "README.md", *(ROOT / "examples").glob("*/README.md"), ROOT / "docs" / "github-action.md"]
    found = [f"{d.relative_to(ROOT)}" for d in docs if stale.search(d.read_text(encoding="utf-8"))]
    assert not found, found


def test_the_old_command_still_runs() -> None:
    done = subprocess.run(
        [sys.executable, "-c", "import sys; from ramp.cli.main import entry; sys.argv=['ramp','--help']; entry()"],
        capture_output=True, text=True, check=False,
    )
    assert done.returncode == 0, done.stderr
    # Invoked as `ramp`, it still introduces itself as waive. CI forces colour, so the
    # usage line arrives with ANSI codes between its words; strip them before looking.
    plain = re.sub(r"\x1b\[[0-9;]*m", "", done.stdout)
    assert "Usage: waive" in plain
