"""Argument shapes models actually sent, read as what they meant.

Every payload here is a failed call from the session store, 2026-09-25 to 2026-10-25,
trimmed. delegate failed 8 of 17 calls and todo 7 of 94, nearly all on shape: the intent
was plain, and each one cost a round to be told so.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig
from ramp.error.types import ToolError
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.builtin.delegate import DelegateTool
from ramp.tool.builtin.todo import TodoList, TodoState, TodoTool
from ramp.tool.lenient import fold_object


class TestDelegateGoals:
    def test_a_json_encoded_list_is_decoded(self) -> None:
        args = DelegateTool().parse_args(
            {"goals": '["List the six directories under services/", "Report each config.py"]'}
        )
        assert args.goals == ["List the six directories under services/", "Report each config.py"]

    def test_one_bare_string_is_one_goal(self) -> None:
        args = DelegateTool().parse_args({"goals": "In src/main.js, list the keys of G"})
        assert args.goals == ["In src/main.js, list the keys of G"]

    def test_an_object_goal_keeps_everything_it_carried(self) -> None:
        args = DelegateTool().parse_args(
            {"goals": [{"goal": "Where is auth handled?", "target": "src/", "pattern": "login"}]}
        )
        assert args.goals == ["Where is auth handled?\ntarget: src/\npattern: login"]

    def test_an_object_with_no_text_still_fails(self) -> None:
        """Only shape is repaired. An object that is not a string in disguise is an
        error the model must see (invariant 1)."""
        with pytest.raises(ToolError, match=r"goals\.0"):
            DelegateTool().parse_args({"goals": [{"files": ["a.py"]}]})

    def test_an_empty_string_is_not_invented_into_a_goal(self) -> None:
        with pytest.raises(ToolError):
            DelegateTool().parse_args({"goals": ""})


def _todo_context(items: list[tuple[str, TodoState]] | None = None) -> ToolContext:
    return ToolContext(
        session_id="s1",
        workdir=Path("."),
        permission=PermissionManager(PermissionConfig(mode="auto")),
        todos=TodoList(items=list(items or [])),
    )


class TestTodoShapes:
    async def test_tasks_with_no_action_means_set(self) -> None:
        tool = TodoTool()
        args = tool.parse_args({"tasks": ["Explore Hermes CLI", "Write the summary"]})
        assert args.action == "set"
        context = _todo_context()
        await tool.run(args, context)
        assert [text for text, _ in context.todos.items] == ["Explore Hermes CLI", "Write the summary"]  # type: ignore[union-attr]

    async def test_object_tasks_carry_their_status(self) -> None:
        tool = TodoTool()
        args = tool.parse_args({
            "action": "set",
            "tasks": [
                {"content": "Reconcile main.js", "status": "completed"},
                {"content": "Make the bundle load", "status": "in_progress"},
                {"description": "Boot in headless Chrome", "status": "pending"},
            ],
        })
        context = _todo_context()
        await tool.run(args, context)
        assert context.todos.items == [  # type: ignore[union-attr]
            ("Reconcile main.js", TodoState.COMPLETED),
            ("Make the bundle load", TodoState.IN_PROGRESS),
            ("Boot in headless Chrome", TodoState.PENDING),
        ]

    async def test_object_tasks_under_text_fold_without_their_status(self) -> None:
        args = TodoTool().parse_args({"action": "set", "tasks": [{"text": "Verify M0 spike claims"}]})
        assert args.tasks == ["Verify M0 spike claims"]

    async def test_zero_based_completed_is_shifted_and_said(self) -> None:
        tool = TodoTool()
        context = _todo_context([(f"t{i}", TodoState.PENDING) for i in range(5)])
        result = await tool.run(tool.parse_args({"action": "complete", "completed": [0, 3, 4]}), context)
        states = [state for _, state in context.todos.items]  # type: ignore[union-attr]
        assert states == [
            TodoState.COMPLETED, TodoState.PENDING, TodoState.PENDING,
            TodoState.COMPLETED, TodoState.COMPLETED,
        ]
        assert "0-based" in result.content

    async def test_one_based_indices_are_untouched(self) -> None:
        tool = TodoTool()
        context = _todo_context([(f"t{i}", TodoState.PENDING) for i in range(3)])
        result = await tool.run(tool.parse_args({"action": "complete", "completed": [1, 3]}), context)
        states = [state for _, state in context.todos.items]  # type: ignore[union-attr]
        assert states == [TodoState.COMPLETED, TodoState.PENDING, TodoState.COMPLETED]
        assert "0-based" not in result.content

    def test_an_unknown_action_is_refused_by_the_schema(self) -> None:
        with pytest.raises(ToolError, match="action"):
            TodoTool().parse_args({"action": "update", "tasks": ["a"]})

    def test_the_shift_flag_is_not_offered_to_the_model(self) -> None:
        schema = TodoTool().json_schema()["function"]["parameters"]
        assert "shifted" not in schema["properties"]
        assert schema["properties"]["action"]["enum"] == ["set", "complete", "clear", "show"]


def test_fold_object_prefers_the_first_lead_key_and_drops_nothing() -> None:
    assert fold_object({"title": "T", "goal": "G", "why": "W"}) == "G\ntitle: T\nwhy: W"
    assert fold_object({"files": ["a"]}) is None
