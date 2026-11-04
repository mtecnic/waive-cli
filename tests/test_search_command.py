"""Searching earlier conversations.

The store holds a few hundred sessions across dozens of directories, and until now the
only way in was a tool call or `waive sessions --search`. `/search` puts it a keystroke
away.

Most of what follows is about one hazard. SQLite's FTS5 `snippet()` marks the words it
matched with literal square brackets, and Rich reads square brackets as markup — so the
naive rendering silently eats the match, and sometimes the rest of the line with it.
That exact bug shipped in headless a few days ago; here it would land on the one part of
the line the user is reading.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.cli.runtime import Runtime
from ramp.session.message import Message, Role
from ramp.tui.app import RampApp
from ramp.tui.commands import COMMANDS, dispatch
from ramp.tui.markup import highlight, safe
from ramp.tui.widgets import Notice


@pytest.fixture
async def runtime(workspace: Path, isolated_home: Path):  # type: ignore[no-untyped-def]
    rt = await Runtime.create(workdir=workspace, home=isolated_home)
    yield rt
    await rt.aclose()


def notices(app: RampApp) -> str:
    return "\n".join(w.notice_text for w in app.query(Notice))


class TestHighlight:
    def test_a_matched_word_becomes_colour(self) -> None:
        assert highlight("the [auth] module") == "the [$ramp-accent]auth[/] module"

    def test_everything_else_is_escaped(self) -> None:
        """A snippet is model- and file-derived text; brackets in it are not markup."""
        rendered = highlight("see src/[id]/page.tsx")

        assert "$ramp-accent" in rendered
        assert "id" in rendered

    def test_text_with_no_match_is_just_escaped(self) -> None:
        assert highlight("nothing to see") == "nothing to see"

    def test_an_unmatched_bracket_does_not_eat_the_line(self) -> None:
        assert "bracket" in highlight("unmatched [ bracket")

    def test_it_survives_rendering(self) -> None:
        """The assertion that actually matters: Rich must print the words."""
        import io

        from rich.console import Console

        console = Console(file=io.StringIO(), width=200, no_color=True)
        console.print(highlight("found [needle] in a haystack").replace("$ramp-accent", "bold"))
        out = console.file.getvalue()  # type: ignore[union-attr]

        assert "needle" in out
        assert "haystack" in out


class TestTheCommand:
    def test_it_is_registered(self) -> None:
        command = COMMANDS.find("search")

        assert command is not None
        assert command.summary
        assert "--here" in command.usage

    async def test_it_finds_something_said_earlier(self, runtime: Runtime) -> None:
        session = await runtime.store.create_session(session_id="older", title="an old chat")
        await runtime.store.add_message(session.id, Message(role=Role.USER, content="the parser blows up on tabs"))

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "search", "parser")
            await pilot.pause()

            assert "tabs" in notices(app)
            assert "an old chat" in notices(app)

    async def test_nothing_found_says_so(self, runtime: Runtime) -> None:
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "search", "zzzznotathing")
            await pilot.pause()

            assert "nothing matching" in notices(app)

    async def test_an_empty_query_prints_usage_and_does_not_raise(
        self, runtime: Runtime
    ) -> None:
        """The command smoke test dispatches every command with an empty remainder."""
        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "search", "")
            await pilot.pause()

            assert "/search" in notices(app)

    async def test_here_narrows_to_this_conversation(self, runtime: Runtime) -> None:
        other = await runtime.store.create_session(session_id="elsewhere", title="another")
        await runtime.store.add_message(other.id, Message(role=Role.USER, content="distinctiveword in another session"))

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "search", "distinctiveword")
            await pilot.pause()
            assert "another" in notices(app), "the unscoped search should find it"

            await dispatch(app, "search", "--here distinctiveword")
            await pilot.pause()
            assert "nothing matching" in notices(app)

    async def test_a_bracketed_snippet_reaches_the_transcript_intact(
        self, runtime: Runtime
    ) -> None:
        """End to end for the hazard: FTS wraps the match in brackets, and the words
        either side of it must still be on screen."""
        session = await runtime.store.create_session(session_id="s2")
        await runtime.store.add_message(session.id, Message(role=Role.USER, content="calling lookup(id) inside the resolver"))

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "search", "resolver")
            await pilot.pause()

            text = notices(app)
            assert "resolver" in text
            assert "lookup" in text

    async def test_a_hostile_session_title_is_escaped(self, runtime: Runtime) -> None:
        """Titles are model-generated."""
        session = await runtime.store.create_session(session_id="s3", title="[bold]gotcha[/]")
        await runtime.store.add_message(session.id, Message(role=Role.USER, content="unusualtoken here"))

        app = RampApp(runtime)
        async with app.run_test() as pilot:
            await pilot.pause()
            await dispatch(app, "search", "unusualtoken")
            await pilot.pause()

            assert "gotcha" in notices(app)


class TestTheTool:
    """`session_search` claimed to be project-scoped and never was; and it set no
    metadata, so every search rendered as a bare tool name in the transcript."""

    async def test_the_description_no_longer_claims_a_scope_it_does_not_have(self) -> None:
        from ramp.tool.registry import ToolRegistry

        registry = ToolRegistry()
        registry.discover()
        tool = registry.get("session_search")

        assert tool is not None
        assert "in this project" not in tool.description
        assert "every project" in tool.description

    async def test_it_reports_what_it_searched_for(self, workspace: Path) -> None:
        from ramp.config.schema import PermissionConfig
        from ramp.permission.manager import PermissionManager
        from ramp.session.store import SessionStore
        from ramp.tool.base import ToolContext
        from ramp.tool.registry import ToolRegistry
        from ramp.tui.presentation import describe

        store = SessionStore(workspace / "s.db")
        await store.open()
        try:
            session = await store.create_session(session_id="s1")
            await store.add_message(session.id, Message(role=Role.USER, content="something about auth"))

            registry = ToolRegistry()
            registry.discover()
            result = await registry.execute(
                "session_search",
                {"query": "auth"},
                ToolContext(
                    session_id="s1",
                    workdir=workspace,
                    permission=PermissionManager(PermissionConfig(mode="auto")),
                    session_store=store,
                ),
            )

            assert result.metadata["pattern"] == "auth"
            assert result.metadata["total_found"] == 1
            # The presenter reads exactly those two keys; without them it fell back.
            assert describe("session_search", result, workspace) == "Searched 'auth' · 1 match"
        finally:
            await store.close()

    async def test_finding_nothing_still_reports_the_count(self, workspace: Path) -> None:
        """The one time the count is most worth showing."""
        from ramp.config.schema import PermissionConfig
        from ramp.permission.manager import PermissionManager
        from ramp.session.store import SessionStore
        from ramp.tool.base import ToolContext
        from ramp.tool.registry import ToolRegistry

        store = SessionStore(workspace / "s.db")
        await store.open()
        try:
            registry = ToolRegistry()
            registry.discover()
            result = await registry.execute(
                "session_search",
                {"query": "nothinghere"},
                ToolContext(
                    session_id="s1",
                    workdir=workspace,
                    permission=PermissionManager(PermissionConfig(mode="auto")),
                    session_store=store,
                ),
            )

            assert result.metadata["total_found"] == 0
        finally:
            await store.close()


def test_safe_is_still_used_for_plain_text() -> None:
    """highlight() is for snippets only; everything else keeps the blunt escape."""
    assert safe("[not a match]") != "[not a match]"
