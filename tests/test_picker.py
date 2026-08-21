"""The model picker, rendered.

Every TUI bug of consequence in this repo was invisible in the source and obvious in a
screenshot, so this asserts against what actually reaches the screen: the picker is
mounted, the list holds every model, the current one is pre-highlighted, and the text
rows of a rendered SVG contain the refs.

`ChoiceDialog` cannot do this job -- its choices sit in a `Horizontal` row that does not
wrap, so it is sized for about four short labels. That is why `ModelPicker` exists and
why the count assertions below matter: a list of twelve must stay usable.
"""

from __future__ import annotations

import asyncio
import re
from html import unescape
from pathlib import Path

import pytest
from textual.widgets import OptionList

from ramp.cli.runtime import Runtime
from ramp.tui.app import RampApp
from ramp.tui.dialogs import ModelPicker

REFS = (
    "lan/unsloth--Qwen3.8-27B-NVFP4",
    "lan2/unsloth--Qwen3.8-27B-NVFP4",
    "lan39/cyankiwi--Qwen3.8-27B-AWQ-INT4",
)


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


def svg_text(path: Path) -> str:
    """The text rows of a rendered screenshot, which is what a user actually sees.

    The unescape is load-bearing. Textual writes every space inside a text row as
    `&#160;`, so a raw substring search finds single words and silently fails on every
    multi-word phrase -- which reads exactly like the widget never rendered.
    """
    rows = re.findall(r"<text[^>]*>(.*?)</text>", path.read_text(), re.S)
    return " ".join(unescape(row) for row in rows).replace("\xa0", " ")


class TestItRenders:
    async def test_every_model_is_on_screen(
        self, runtime: Runtime, tmp_path: Path
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.push_screen(ModelPicker("subagent", REFS, current=REFS[1]))
            await pilot.pause()

            shot = tmp_path / "picker.svg"
            app.save_screenshot(str(shot))

        rendered = svg_text(shot)
        assert "which model runs subagent?" in rendered
        for ref in REFS:
            assert ref in rendered, f"{ref} never reached the screen"

    async def test_a_long_list_still_shows_the_question_and_the_hint(
        self, runtime: Runtime, tmp_path: Path
    ) -> None:
        """Twelve models is one Ollama box. The row-of-buttons dialog clips at four."""
        many = tuple(f"lan/model-{i:02d}" for i in range(12))
        app = RampApp(runtime)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.push_screen(ModelPicker("main", many, current=many[0]))
            await pilot.pause()

            shot = tmp_path / "many.svg"
            app.save_screenshot(str(shot))

        rendered = svg_text(shot)
        assert "which model runs main?" in rendered
        assert "esc keeps current" in rendered
        assert "model-00" in rendered

    async def test_the_detail_line_explains_the_role(
        self, runtime: Runtime, tmp_path: Path
    ) -> None:
        app = RampApp(runtime)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.push_screen(
                ModelPicker("main", REFS, current=REFS[0], detail="wants the largest window")
            )
            await pilot.pause()
            shot = tmp_path / "detail.svg"
            app.save_screenshot(str(shot))

        assert "wants the largest window" in svg_text(shot)


class TestItAnswers:
    async def test_the_current_choice_starts_highlighted(self, runtime: Runtime) -> None:
        """The common answer is "yes, that one" -- it should be one keypress."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            picker = ModelPicker("subagent", REFS, current=REFS[2])
            app.push_screen(picker)
            await pilot.pause()

            options = picker.query_one("#choices", OptionList)
            assert options.highlighted == 2

    async def test_enter_returns_the_highlighted_ref(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            answer = asyncio.ensure_future(app._pick_model("subagent", REFS, current=REFS[0]))
            await pilot.pause()

            await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()

            assert await answer == REFS[1]

    async def test_escape_keeps_what_is_already_configured(self, runtime: Runtime) -> None:
        """Cancelling must not clear a role. Nothing is safer than nothing here."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            answer = asyncio.ensure_future(app._pick_model("main", REFS, current=REFS[2]))
            await pilot.pause()

            await pilot.press("escape")
            await pilot.pause()

            assert await answer == REFS[2]

    async def test_a_cancelled_turn_releases_the_picker(self, runtime: Runtime) -> None:
        """A pending question that nobody can answer wedges whatever awaited it."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            answer = asyncio.ensure_future(app._pick_model("main", REFS, current=REFS[0]))
            await pilot.pause()

            assert app._release_pending_asks() == 1
            # Empty, not the current ref: a released question was not answered, and
            # `/models` treats an empty answer as a cancel rather than a confirmation.
            assert await answer == ""


class TestTheSlashCommand:
    def test_models_is_registered_with_a_usage_line(self) -> None:
        from ramp.tui.commands import COMMANDS

        command = COMMANDS.find("models")
        assert command is not None
        assert command.usage == "/models"

    def test_every_role_has_a_description_for_the_picker(self) -> None:
        """The detail line is the human-facing half of the ranking in provider/assign."""
        from ramp.provider.assign import ROLES
        from ramp.tui.commands import _ROLE_DETAIL

        assert set(_ROLE_DETAIL) == set(ROLES)
