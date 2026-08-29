"""The task list survives a stop and a resume.

For a build spanning days this was the hole: `TodoList()` was constructed per runtime
and never read back, so every morning started from an empty list. Now every mutation
writes through to the store and `start_session` loads it onto the live ToolContext.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig
from ramp.permission.manager import PermissionManager
from ramp.session.store import SessionStore
from ramp.tool.base import ToolContext
from ramp.tool.builtin.todo import TodoList, TodoState, TodoTool


@pytest.fixture
async def store(tmp_path: Path) -> SessionStore:
    s = SessionStore(tmp_path / "sessions.db")
    await s.open()
    yield s
    await s.close()


def context(tmp_path: Path, store: SessionStore, todos: TodoList) -> ToolContext:
    return ToolContext(
        session_id="s1",
        workdir=tmp_path,
        permission=PermissionManager(PermissionConfig(mode="auto")),
        todos=todos,
        session_store=store,
    )


class TestWriteThrough:
    async def test_set_persists(self, tmp_path: Path, store: SessionStore) -> None:
        await store.create_session(workdir=str(tmp_path), session_id="s1")
        tool = TodoTool()
        await tool.run(
            tool.input_model(action="set", tasks=["build", "test", "ship"], in_progress=1),
            context(tmp_path, store, TodoList()),
        )
        assert await store.load_todos("s1") == [
            ("build", "in_progress"), ("test", "pending"), ("ship", "pending"),
        ]

    async def test_complete_persists(self, tmp_path: Path, store: SessionStore) -> None:
        await store.create_session(workdir=str(tmp_path), session_id="s1")
        todos = TodoList(items=[("a", TodoState.PENDING), ("b", TodoState.PENDING)])
        tool = TodoTool()
        await tool.run(
            tool.input_model(action="complete", completed=[1], in_progress=2),
            context(tmp_path, store, todos),
        )
        stored = await store.load_todos("s1")
        assert stored[0] == ("a", "completed")
        assert stored[1] == ("b", "in_progress")

    async def test_clear_persists_the_emptiness(self, tmp_path: Path, store: SessionStore) -> None:
        await store.create_session(workdir=str(tmp_path), session_id="s1")
        todos = TodoList(items=[("a", TodoState.PENDING)])
        tool = TodoTool()
        await tool.run(tool.input_model(action="clear"), context(tmp_path, store, todos))
        assert await store.load_todos("s1") == []

    async def test_show_does_not_touch_the_store(self, tmp_path: Path, store: SessionStore) -> None:
        await store.create_session(workdir=str(tmp_path), session_id="s1")
        await store.save_todos("s1", [("existing", "pending")])
        tool = TodoTool()
        # In-memory list is empty; show must not clobber the stored one with it.
        await tool.run(tool.input_model(action="show"), context(tmp_path, store, TodoList()))
        assert await store.load_todos("s1") == [("existing", "pending")]

    async def test_no_store_degrades_to_in_memory(self, tmp_path: Path) -> None:
        """Subagents get no session store; the tool must keep working."""
        todos = TodoList()
        tool = TodoTool()
        ctx = ToolContext(
            session_id="sub",
            workdir=tmp_path,
            permission=PermissionManager(PermissionConfig(mode="auto")),
            todos=todos,
        )
        result = await tool.run(tool.input_model(action="set", tasks=["x"]), ctx)
        assert not result.is_error
        assert todos.items == [("x", TodoState.PENDING)]


class TestRoundTrip:
    async def test_the_list_survives_a_reopen(self, tmp_path: Path) -> None:
        """The full shape of a resume: store closed and reopened, list intact."""
        first = SessionStore(tmp_path / "s.db")
        await first.open()
        await first.create_session(workdir=str(tmp_path), session_id="s1")
        await first.save_todos("s1", [("build the thing", "in_progress"), ("ship it", "pending")])
        await first.close()

        second = SessionStore(tmp_path / "s.db")
        await second.open()
        try:
            stored = await second.load_todos("s1")
            items = [(text, TodoState(state)) for text, state in stored]
            assert items == [
                ("build the thing", TodoState.IN_PROGRESS),
                ("ship it", TodoState.PENDING),
            ]
        finally:
            await second.close()

    async def test_a_fresh_session_loads_empty(self, tmp_path: Path, store: SessionStore) -> None:
        await store.create_session(workdir=str(tmp_path), session_id="s1")
        assert await store.load_todos("s1") == []
