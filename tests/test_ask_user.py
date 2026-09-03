"""ask_user: the mechanism behind "stop and ask one specific question".

The load-bearing behaviour is the *absence* half (invariant 16): a run with nobody in
it must never block on a human answer, so the tool has to vanish from the schema when
no handler is wired -- being offered and refusing would still cost the model a wasted
round trip per attempt, and a hidden tool costs nothing.
"""

from __future__ import annotations

import io
import re
import sys
from html import unescape
from pathlib import Path

import pytest
from rich.console import Console

from ramp.agent.ask import AskRequest
from ramp.cli.headless import make_ask_handler
from ramp.config.schema import PermissionConfig
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry


@pytest.fixture
def registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.discover()
    return reg


def context(workdir: Path, ask_handler: object = None) -> ToolContext:
    return ToolContext(
        session_id="s",
        workdir=workdir,
        permission=PermissionManager(PermissionConfig(mode="auto")),
        ask_handler=ask_handler,
    )


def answer_with(value: str):  # type: ignore[no-untyped-def]
    async def handler(request: AskRequest) -> str:
        handler.seen = request  # type: ignore[attr-defined]
        return value

    handler.seen = None  # type: ignore[attr-defined]
    return handler


class TestVisibility:
    def test_hidden_when_nobody_can_answer(
        self, registry: ToolRegistry, tmp_path: Path
    ) -> None:
        offered = {tool.name for tool in registry.available(context(tmp_path))}
        assert "ask_user" not in offered

    def test_hidden_with_no_context_at_all(self, registry: ToolRegistry) -> None:
        offered = {tool.name for tool in registry.available(None)}
        assert "ask_user" not in offered

    async def test_offered_once_a_handler_is_wired(
        self, registry: ToolRegistry, tmp_path: Path
    ) -> None:
        handler = answer_with("yes")
        offered = {tool.name for tool in registry.available(context(tmp_path, handler))}
        assert "ask_user" in offered

    async def test_survives_plan_mode(
        self, registry: ToolRegistry, tmp_path: Path
    ) -> None:
        """Asking a clarifying question while planning is planning."""
        handler = answer_with("yes")
        ctx = context(tmp_path, handler)
        ctx.read_only = True
        offered = {tool.name for tool in registry.available(ctx)}
        assert "ask_user" in offered


class TestExecution:
    async def test_the_answer_comes_back_as_the_result(
        self, registry: ToolRegistry, tmp_path: Path
    ) -> None:
        handler = answer_with("port 8080")
        result = await registry.execute(
            "ask_user", {"question": "Which port?"}, context(tmp_path, handler)
        )
        assert not result.is_error
        assert "port 8080" in result.content
        assert result.metadata["answered"] is True

    async def test_options_reach_the_handler(
        self, registry: ToolRegistry, tmp_path: Path
    ) -> None:
        handler = answer_with("sqlite")
        await registry.execute(
            "ask_user",
            {"question": "Which database?", "options": ["sqlite", "postgres"]},
            context(tmp_path, handler),
        )
        assert handler.seen.options == ("sqlite", "postgres")  # type: ignore[attr-defined]

    async def test_a_dismissed_question_is_not_an_answer(
        self, registry: ToolRegistry, tmp_path: Path
    ) -> None:
        """"" is the refusing default everywhere in the ask machinery: the model is
        told to proceed on judgment, never handed a fabricated answer."""
        handler = answer_with("")
        result = await registry.execute(
            "ask_user", {"question": "Deploy?"}, context(tmp_path, handler)
        )
        assert not result.is_error
        assert "best judgment" in result.content
        assert result.metadata["answered"] is False

    async def test_calling_it_unwired_refuses_with_advice(
        self, registry: ToolRegistry, tmp_path: Path
    ) -> None:
        """Hidden or not, a model may still emit the call; the refusal must tell it
        what to do instead, not just say no."""
        result = await registry.execute(
            "ask_user", {"question": "Deploy?"}, context(tmp_path)
        )
        assert result.is_error
        assert "best judgment" in result.content


class _TtyStdin(io.StringIO):
    def isatty(self) -> bool:
        return True


class TestHeadless:
    async def test_a_number_picks_the_option_it_labels(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stdin", _TtyStdin("2\n"))
        handler = make_ask_handler(Console(file=io.StringIO()))
        answer = await handler(AskRequest("Which db?", options=("sqlite", "postgres")))
        assert answer == "postgres"

    async def test_free_text_wins_over_the_options(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stdin", _TtyStdin("mariadb\n"))
        handler = make_ask_handler(Console(file=io.StringIO()))
        answer = await handler(AskRequest("Which db?", options=("sqlite", "postgres")))
        assert answer == "mariadb"

    async def test_no_tty_means_no_answer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The belt to the wiring's braces: even if a handler is wired into an
        unattended run by mistake, EOF reads as "no answer", never as consent."""
        monkeypatch.setattr(sys, "stdin", io.StringIO("yes\n"))
        handler = make_ask_handler(Console(file=io.StringIO()))
        assert await handler(AskRequest("Deploy?")) == ""


def svg_text(path: Path) -> str:
    """Unescaped text rows of a screenshot -- see test_picker for why unescape."""
    rows = re.findall(r"<text[^>]*>(.*?)</text>", path.read_text(), re.S)
    return " ".join(unescape(row) for row in rows).replace("\xa0", " ")


class TestTheDialog:
    async def test_it_renders_question_options_and_hint(
        self, workspace: Path, isolated_home: Path, tmp_path: Path
    ) -> None:
        from ramp.cli.runtime import Runtime
        from ramp.tui.app import RampApp
        from ramp.tui.dialogs import AskDialog

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            app = RampApp(runtime)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                app.push_screen(AskDialog("Which port?", ("8080", "keep the default")))
                await pilot.pause()
                shot = tmp_path / "ask.svg"
                app.save_screenshot(str(shot))
            rendered = svg_text(shot)
            assert "Which port?" in rendered
            assert "8080" in rendered
            assert "keep the default" in rendered
            assert "esc = no answer" in rendered
        finally:
            await runtime.aclose()

    async def test_typed_text_answers_and_escape_refuses(
        self, workspace: Path, isolated_home: Path
    ) -> None:
        from ramp.cli.runtime import Runtime
        from ramp.tui.app import RampApp
        from ramp.tui.dialogs import AskDialog

        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            app = RampApp(runtime)
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                answers: list[str | None] = []
                # No options: the text line has focus, so typing starts immediately.
                app.push_screen(AskDialog("Which port?"), answers.append)
                await pilot.pause()
                await pilot.press(*"9090", "enter")
                await pilot.pause()
                assert answers == ["9090"]

                app.push_screen(AskDialog("Deploy?"), answers.append)
                await pilot.pause()
                await pilot.press("escape")
                await pilot.pause()
                assert answers == ["9090", ""]
        finally:
            await runtime.aclose()
