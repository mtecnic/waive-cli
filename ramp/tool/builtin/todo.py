"""todo -- the task list the user follows progress through."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register


class TodoState(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


@dataclass(slots=True)
class TodoList:
    """One session's tasks. Held in ToolContext, not globally."""

    items: list[tuple[str, TodoState]] = field(default_factory=list)

    def render(self) -> str:
        if not self.items:
            return "[no tasks]"
        marks = {
            TodoState.PENDING: "[ ]",
            TodoState.IN_PROGRESS: "[~]",
            TodoState.COMPLETED: "[x]",
        }
        return "\n".join(f"{marks[state]} {text}" for text, state in self.items)


class TodoInput(BaseModel):
    action: str = Field(
        description="'set' to replace the list, 'clear' to remove it, or 'show' to display it"
    )
    tasks: list[str] | None = Field(
        default=None,
        description=(
            "Task descriptions, in order, for action='set'. An empty list clears the "
            "list, the same as action='clear'."
        ),
    )
    in_progress: int | None = Field(
        default=None, ge=1, description="1-based index of the task currently being worked on"
    )
    completed: list[int] | None = Field(
        default=None, description="1-based indices of finished tasks"
    )


class TodoTool(ToolBase[TodoInput]):
    name = "todo"
    description = (
        "Track a multi-step task. Call with action='set' and the full list, marking "
        "which item is in progress and which are done. Update it as you go -- it is "
        "how the user follows what you are doing. Skip it for single-step work. "
        "Call action='clear' once the work is finished and the list is no longer "
        "worth showing."
    )
    toolset = "planning"
    permission_action = None
    mutates = False
    input_model = TodoInput

    async def run(self, args: TodoInput, context: ToolContext) -> ToolResult:
        todos = context.todos
        if todos is None:
            raise ToolError(ToolErrorKind.EXECUTION_ERROR, "no task list in this context")

        if args.action == "clear" or (args.action == "set" and args.tasks == []):
            # There was no way out of a finished list: 'set' rejected both an empty
            # list and null, so the last five completed items stayed pinned on screen
            # until some unrelated task happened to replace them. A user hit this and
            # ended up parking a single "-" item there to make it inert.
            todos.items = []
            return ToolResult(content="[task list cleared]", metadata={"done": 0, "total": 0})

        if args.action == "show":
            return ToolResult(
                content=todos.render(),
                metadata={
                    "done": sum(1 for _, st in todos.items if st is TodoState.COMPLETED),
                    "total": len(todos.items),
                },
            )

        if args.action != "set":
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"action must be 'set', 'clear' or 'show', got {args.action!r}",
            )
        if args.tasks is None:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                "tasks is required for action='set'; pass an empty list or "
                "action='clear' to remove the list",
            )

        completed = set(args.completed or [])
        items: list[tuple[str, TodoState]] = []
        for index, text in enumerate(args.tasks, start=1):
            if index in completed:
                state = TodoState.COMPLETED
            elif index == args.in_progress:
                state = TodoState.IN_PROGRESS
            else:
                state = TodoState.PENDING
            items.append((text, state))

        todos.items = items
        done = sum(1 for _, s in items if s is TodoState.COMPLETED)
        return ToolResult(
            content=f"{todos.render()}\n\n({done}/{len(items)} complete)",
            display=todos.render(),
            metadata={"done": done, "total": len(items)},
        )


register(TodoTool())
