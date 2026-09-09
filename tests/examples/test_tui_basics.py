"""examples/tui-basics: the panels' contents, and the slash commands behind them.

The interface itself is driven the way `tests/test_interface.py` drives it -- a real
`RampApp` under `run_test()`, commands delivered through `dispatch` -- so the assertion
is that the app answers, not that a string was formatted. The commands exercised here
are the read-only ones; `/model`, `/models` and `/goal` reach the network or start a
turn, and this example never has an endpoint.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from ramp.cli.main import app
from ramp.cli.runtime import Runtime
from ramp.tui.app import RampApp
from ramp.tui.commands import COMMANDS, dispatch
from ramp.tui.widgets import Notice
from tests.examples.corpus import argv, assert_output, block, blocks, output, readme_of
from tests.scripted import text_turn

#: Commands that only read state. Everything left out either starts a turn or probes
#: an endpoint, and this example is hermetic.
tui_basics_read_only = (
    "help", "tools", "skills", "context", "mode", "think", "effort", "density",
    "memory", "last", "reasoning", "diff", "approve", "processes", "sessions",
)


def _slash_names() -> list[str]:
    """The `/name` of every line in the README's one `tui` block."""
    tui_blocks = [b for b in blocks(readme_of("tui-basics")) if b.role == "tui"]
    assert len(tui_blocks) == 1, "the README should carry exactly one tui block"
    return [
        line.split()[0][1:] for line in tui_blocks[0].body.splitlines() if line.startswith("/")
    ]


def test_the_tools_table_is_what_the_tools_panel_shows(
    scripted_cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    ws = tmp_path / "tui-basics-workspace"
    ws.mkdir()
    scripted_cli("tui-basics", workspace=ws)
    monkeypatch.chdir(ws)

    result = CliRunner().invoke(app, argv(block("tui-basics", "tools")))

    assert result.exit_code == 0, result.output
    assert_output(output("tui-basics", "tools"), result.output)


def test_a_headless_prompt_is_listed_as_a_session(
    scripted_cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    ws = tmp_path / "tui-basics-workspace"
    ws.mkdir()
    scripted_cli("tui-basics", text_turn("ARCH.md holds the specification."), workspace=ws)
    monkeypatch.chdir(ws)

    asked = CliRunner().invoke(app, argv(block("tui-basics", "ask")))
    assert asked.exit_code == 0, asked.output
    assert_output(output("tui-basics", "ask"), asked.output)

    listed = CliRunner().invoke(app, argv(block("tui-basics", "sessions")))
    assert listed.exit_code == 0, listed.output
    assert_output(output("tui-basics", "sessions"), listed.output)


def test_the_readme_lists_every_slash_command() -> None:
    """A command added to ramp and not to the README is a command nobody finds."""
    assert _slash_names() == sorted(c.name for c in COMMANDS.commands)


async def test_every_documented_read_only_command_answers_in_the_running_app(
    isolated_home: Path, tmp_path: Path
) -> None:
    documented = set(_slash_names())
    assert set(tui_basics_read_only) <= documented

    ws = tmp_path / "tui-basics-app"
    ws.mkdir()
    runtime = await Runtime.create(workdir=ws, home=isolated_home)
    try:
        interface = RampApp(runtime)
        async with interface.run_test() as pilot:
            await pilot.pause()
            for name in tui_basics_read_only:
                assert await dispatch(interface, name, ""), f"/{name} was not handled"
                await pilot.pause()
            notices = [w for w in interface.transcript.children if isinstance(w, Notice)]
            rendered = "\n".join(n.notice_text for n in notices)
        for name in tui_basics_read_only:
            assert f"/{name}" in rendered or name in rendered, f"/{name} printed nothing"
    finally:
        await runtime.aclose()
