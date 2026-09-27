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
        assert command.usage == "/models [role]"

    def test_the_two_model_commands_say_which_one_persists(self) -> None:
        """One letter apart, opposite effects, and neither summary said so.

        `/model lan/X` reports success, lasts the session and is gone after a restart;
        `/models` writes the file. A user who liked an ad-hoc pick had no way to know
        which of the two would keep it.
        """
        from ramp.tui.commands import COMMANDS

        one = COMMANDS.find("model")
        many = COMMANDS.find("models")
        keep = COMMANDS.find("keep")
        assert one is not None and many is not None and keep is not None

        assert "this session only" in one.summary
        assert "saved" in many.summary
        assert "Save" in keep.summary

    def test_every_role_has_a_description_for_the_picker(self) -> None:
        """The detail line is the human-facing half of the ranking in provider/assign.

        It lives beside the ranking, not beside the picker, because there are now two
        surfaces asking the same question -- `/models` and `ramp scan --auto` -- and the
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
    runs as a worker now; this drives the full typed path and answers the dialogs."""

    async def test_typed_models_command_stays_interactive(self, runtime: Runtime) -> None:
        import asyncio

        from ramp.provider.cache import DiscoveryResult
        from ramp.provider.endpoint import ModelInfo

        async def canned_discovery() -> dict:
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
            app.prompt.text = "/models"
            await pilot.press("enter")

            mounted = False
            for _ in range(80):
                await asyncio.sleep(0.1)
                await pilot.pause()
                if type(app.screen).__name__ == "ModelPicker":
                    mounted = True
                    break
            assert mounted, "the picker must appear"

            # Answer every role picker; a deadlocked pump would ignore the keys.
            for _ in range(4):
                if type(app.screen).__name__ != "ModelPicker":
                    break
                await pilot.press("escape")
                for _ in range(20):
                    await asyncio.sleep(0.1)
                    await pilot.pause()
                    if type(app.screen).__name__ != "ModelPicker":
                        break
            assert type(app.screen).__name__ != "ModelPicker", "escape must be heard"
            await asyncio.sleep(0.5)  # let the dispatch worker settle before teardown
            await pilot.pause()


class TestModelsTakesEffectLive:
    """/models must re-route the RUNNING session, not just the file.

    The recorded failure: a fresh TUI, /models, roles picked and saved — and the very
    next turn hit the old endpoint anyway, because the loop's model_ref was a string
    captured at mount that nothing updated. The /model command shipped this exact bug
    once already; its docstring ("both places, and that is the point") now applies to
    the plural command too.
    """

    async def test_picking_updates_the_running_loop(self, runtime: Runtime) -> None:
        import asyncio

        from ramp.provider.cache import DiscoveryResult
        from ramp.provider.endpoint import ModelInfo

        async def canned_discovery() -> dict:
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

            app.prompt.text = "/models"
            await pilot.press("enter")
            for _ in range(80):
                await asyncio.sleep(0.1)
                await pilot.pause()
                if type(app.screen).__name__ == "ModelPicker":
                    break
            # Enter SELECTS the highlighted option (the one offered model) for each
            # of the three roles — escape would keep the old assignment.
            for _ in range(3):
                await pilot.press("enter")
                for _ in range(20):
                    await asyncio.sleep(0.1)
                    await pilot.pause()
                    if type(app.screen).__name__ != "ModelPicker":
                        break
            await asyncio.sleep(0.5)
            await pilot.pause()

            assert app.loop.model_ref == "lanNEW/fresh-model", (
                f"loop still routed to {app.loop.model_ref!r} (was {before!r})"
            )
            assert app.model_ref == "lanNEW/fresh-model"
            assert runtime.config.model.roles["main"][0] == "lanNEW/fresh-model"


class TestKeepingAnAdHocPick:
    """`/model lan/X` proves a box good in seconds and evaporates on restart.

    The only way to keep it was `/models`, which walked all three roles -- so keeping a
    choice you had already made cost two more decisions, on roles you were happy with.
    Re-confirming a choice is how a wrong one gets made.
    """

    @pytest.fixture
    def config_file(self, isolated_home: Path) -> Path:
        path = isolated_home / "config.yaml"
        path.write_text(
            "# hand-written, comments must survive\n"
            "model:\n"
            "  roles:\n"
            "    main:\n"
            "      - lan/old-main\n"
            "    subagent:\n"
            "      - lan/old-sub\n"
            "    mechanical:\n"
            "      - lan/old-mech\n"
            "\nproviders:\n"
            '  - {name: lan, url: "http://192.0.2.24:8000"}\n',
            encoding="utf-8",
        )
        return path

    async def _keep(self, runtime: Runtime, ref: str, rest: str = "") -> RampApp:
        from ramp.tui.commands import dispatch

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "model", ref)
            await pilot.pause()
            await dispatch(app, "keep", rest)
            await pilot.pause()
        return app

    async def test_it_writes_only_the_named_role(
        self, runtime: Runtime, config_file: Path
    ) -> None:
        import yaml

        runtime.config.model.roles = {
            "main": ["lan/old-main"],
            "subagent": ["lan/old-sub"],
            "mechanical": ["lan/old-mech"],
        }

        await self._keep(runtime, "lan/chosen", rest="mechanical")

        roles = yaml.safe_load(config_file.read_text())["model"]["roles"]
        assert roles["mechanical"][0] == "lan/chosen"
        assert roles["main"] == ["lan/old-main"], "main was not being changed"
        assert roles["subagent"] == ["lan/old-sub"]

    async def test_it_defaults_to_main(self, runtime: Runtime, config_file: Path) -> None:
        import yaml

        runtime.config.model.roles = {"main": ["lan/old-main"]}

        await self._keep(runtime, "lan/chosen")

        roles = yaml.safe_load(config_file.read_text())["model"]["roles"]
        assert roles["main"][0] == "lan/chosen"

    async def test_the_old_primary_stays_as_a_fallback(
        self, runtime: Runtime, config_file: Path
    ) -> None:
        """Promoting a ref must not throw away the chain behind it."""
        import yaml

        runtime.config.model.roles = {"main": ["lan/old-main", "lan2/backup"]}

        await self._keep(runtime, "lan/chosen")

        roles = yaml.safe_load(config_file.read_text())["model"]["roles"]
        assert roles["main"] == ["lan/chosen", "lan/old-main", "lan2/backup"]

    async def test_the_comments_survive(self, runtime: Runtime, config_file: Path) -> None:
        runtime.config.model.roles = {"main": ["lan/old-main"]}

        await self._keep(runtime, "lan/chosen")

        assert "# hand-written, comments must survive" in config_file.read_text()

    async def test_keeping_what_is_already_primary_writes_nothing(
        self, runtime: Runtime, config_file: Path
    ) -> None:
        runtime.config.model.roles = {"main": ["lan/old-main"]}
        before = config_file.read_text()

        await self._keep(runtime, "lan/old-main")

        assert config_file.read_text() == before

    async def test_an_unknown_role_is_refused(
        self, runtime: Runtime, config_file: Path
    ) -> None:
        from ramp.tui.commands import dispatch

        before = config_file.read_text()
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "model", "lan/chosen")
            await pilot.pause()
            await dispatch(app, "keep", "orchestrator")
            await pilot.pause()

        assert config_file.read_text() == before

    async def test_a_borrowed_provider_is_written_too(
        self, runtime: Runtime, config_file: Path
    ) -> None:
        """`adopt` writes no config, so the role ref would name a provider that is gone.

        A borrowed model lives in this process only -- deliberately, so a colleague's box
        cannot quietly become the machine's default. Keeping one therefore has to write
        the endpoint as well, or the saved ref resolves to nothing on the next start.
        """
        import yaml

        from ramp.tui.commands import dispatch

        runtime.config.model.roles = {"main": ["lan/old-main"]}
        runtime.providers.adopt("borrowed", "http://192.0.2.77:8000")

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            app.adopted["borrowed"] = "http://192.0.2.77:8000"
            await dispatch(app, "model", "borrowed/their-model")
            await pilot.pause()
            await dispatch(app, "keep", "")
            await pilot.pause()

        written = yaml.safe_load(config_file.read_text())
        names = {p["name"]: p["url"] for p in written["providers"]}
        assert names["borrowed"] == "http://192.0.2.77:8000"
        assert written["model"]["roles"]["main"][0] == "borrowed/their-model"


class TestModelsCanFixOneRole:
    async def test_an_unknown_role_is_refused(self, runtime: Runtime) -> None:
        from ramp.tui.commands import dispatch

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "models", "orchestrator")
            await pilot.pause()

            from ramp.tui.widgets import Notice

            said = "\n".join(
                w.notice_text for w in app.transcript.children if isinstance(w, Notice)
            )
            assert "no role" in said
