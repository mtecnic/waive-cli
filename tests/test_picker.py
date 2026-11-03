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
    def test_model_is_registered_with_a_usage_line(self) -> None:
        from ramp.tui.commands import COMMANDS

        command = COMMANDS.find("model")
        assert command is not None
        assert command.usage == "/model [ref | host[:port]]"

    def test_models_still_reaches_it(self) -> None:
        """`/models` was a separate command for months; muscle memory outlives a merge."""
        from ramp.tui.commands import COMMANDS

        assert COMMANDS.find("models") is COMMANDS.find("model")

    def test_the_retired_commands_are_gone(self) -> None:
        """`/models` and `/keep` are the manager now, not two more ways in.

        Three commands for one question is what made `/model` and `/models` -- one letter
        apart, opposite persistence -- a trap in the first place.
        """
        from ramp.tui.commands import COMMANDS

        assert COMMANDS.find("keep") is None
        assert [c.name for c in COMMANDS.commands].count("model") == 1

    def test_the_legend_carries_what_the_command_name_used_to(self) -> None:
        """Session-only vs saved was the difference between two command names.

        On one screen it has to be the keys that say so, or the distinction is simply
        lost -- which is the risk of merging them at all.
        """
        from ramp.tui.dialogs import LEGEND

        legend = " ".join(LEGEND)
        assert "session" in legend
        assert "save" in legend

    def test_every_role_has_a_description_for_the_picker(self) -> None:
        """The detail line is the human-facing half of the ranking in provider/assign.

        It lives beside the ranking, not beside the picker, because there are now two
        surfaces asking the same question -- `/models` and `waive scan --auto` -- and the
        TUI's private copy had already gone stale on `mechanical`, still describing it as
        wanting speed after the ranking was fixed to require it hold main's window.
        """
        from ramp.config.schema import ROLES
        from ramp.provider.assign import ROLE_DETAIL

        assert set(ROLE_DETAIL) == set(ROLES)


class TestDuplicateRefs:
    """Two similar models must not crash the screen.

    `Option(id=ref)` required uniqueness that refs do not have: one endpoint serving
    `llama3:8b` and `org/llama3:8b` shortens both to the same ref, and OptionList
    raised DuplicateID while the picker mounted — the models screen crashed the TUI
    for having two similar models. Identity is by index now.
    """

    async def test_duplicate_refs_mount_and_select(self, runtime: Runtime) -> None:
        refs = ("lan/llama3:8b", "lan/llama3:8b", "lan2/other")
        app = RampApp(runtime)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            picked: list[str] = []
            app.push_screen(ModelPicker("main", refs), picked.append)
            await pilot.pause()

            assert type(app.screen).__name__ == "ModelPicker", "the screen must mount"
            await pilot.press("down", "down", "enter")  # third row
            await pilot.pause()
            assert picked == ["lan2/other"]

    async def test_selection_returns_the_ref_not_an_id(self, runtime: Runtime) -> None:
        """Refs with characters an id would reject (slashes, colons) round-trip."""
        refs = ("lan/unsloth--Qwen3.8-27B-NVFP4", "lan39/model:latest")
        app = RampApp(runtime)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            picked: list[str] = []
            app.push_screen(ModelPicker("subagent", refs, current=refs[1]), picked.append)
            await pilot.pause()
            await pilot.press("enter")  # current pre-highlighted -> single keypress
            await pilot.pause()
            assert picked == ["lan39/model:latest"]


class TestDispatchNeverBlocksThePump:
    """/models froze the whole TUI: on_submit awaited dispatch ON the message pump,
    and the picker's answer callback was queued on that same blocked pump — a
    deadlock the keyboard could not break (reproduced: 200s, zero paints). Dispatch
    runs as a worker now; this drives the full typed path and answers the dialog.

    Still driven through the typed command after the manager replaced the per-role
    pickers, because the deadlock was in dispatch rather than in any one screen."""

    async def test_typed_model_command_stays_interactive(self, runtime: Runtime) -> None:
        import asyncio

        from ramp.provider.cache import DiscoveryResult
        from ramp.provider.endpoint import ModelInfo

        async def canned_discovery(*, force: bool = False) -> dict:
            return {
                "lan": DiscoveryResult(
                    address="http://192.0.2.24:8000",
                    healthy=True,
                    models=[ModelInfo(id="/app/models/test-model", context_window=65536)],
                )
            }

        runtime.providers.discover_all = canned_discovery  # type: ignore[method-assign]

        app = RampApp(runtime)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            app.prompt.text = "/model"
            await pilot.press("enter")

            mounted = False
            for _ in range(80):
                await asyncio.sleep(0.1)
                await pilot.pause()
                if type(app.screen).__name__ == "ModelManager":
                    mounted = True
                    break
            assert mounted, "the manager must appear"

            # A deadlocked pump would ignore the key.
            await pilot.press("escape")
            for _ in range(20):
                await asyncio.sleep(0.1)
                await pilot.pause()
                if type(app.screen).__name__ != "ModelManager":
                    break
            assert type(app.screen).__name__ != "ModelManager", "escape must be heard"
            await asyncio.sleep(0.5)  # let the dispatch worker settle before teardown
            await pilot.pause()


class TestTheManagerTakesEffectLive:
    """Assigning must re-route the RUNNING session, not just the file.

    The recorded failure: a fresh TUI, roles picked and saved — and the very next turn
    hit the old endpoint anyway, because the loop's model_ref was a string captured at
    mount that nothing updated. `/model` shipped this exact bug once already.
    """

    async def test_saving_main_updates_the_running_loop(self, runtime: Runtime) -> None:
        import asyncio

        from ramp.provider.cache import DiscoveryResult
        from ramp.provider.endpoint import ModelInfo

        async def canned_discovery(*, force: bool = False) -> dict:
            return {
                "lanNEW": DiscoveryResult(
                    address="http://192.0.2.99:8000",
                    healthy=True,
                    models=[ModelInfo(id="/app/models/fresh-model", context_window=65536)],
                )
            }

        runtime.providers.discover_all = canned_discovery  # type: ignore[method-assign]

        app = RampApp(runtime)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            assert app.loop is not None
            before = app.loop.model_ref

            app.prompt.text = "/model"
            await pilot.press("enter")
            for _ in range(80):
                await asyncio.sleep(0.1)
                await pilot.pause()
                if type(app.screen).__name__ == "ModelManager":
                    break
            await pilot.press("m")
            for _ in range(40):
                await asyncio.sleep(0.1)
                await pilot.pause()
                if type(app.screen).__name__ != "ModelManager":
                    break
            await asyncio.sleep(0.5)
            await pilot.pause()

            assert app.loop.model_ref == "lanNEW/fresh-model", (
                f"loop still routed to {app.loop.model_ref!r} (was {before!r})"
            )
            assert app.model_ref == "lanNEW/fresh-model"
            assert runtime.config.model.roles["main"][0] == "lanNEW/fresh-model"
