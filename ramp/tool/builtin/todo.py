"""todo -- the task list the user follows progress through."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Annotated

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
        description=(
            "'complete' to tick items off the existing list, 'set' to replace the list, "
            "'clear' to remove it, or 'show' to display it"
        )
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
    completed: list[Annotated[int, Field(ge=1)]] | None = Field(
        default=None,
        description=(
            "1-based indices of finished tasks. With action='complete' these are the "
            "only items that change; the task text is left alone."
        ),
    )


class TodoTool(ToolBase[TodoInput]):
    name = "todo"
    description = (
        "Track a multi-step task. Call with action='set' and the full list to create "
        "it. As you finish each item call action='complete' with its number -- that is "
        "one cheap call and does not disturb the other tasks. Update it as you go: it "
        "is how the user follows what you are doing. Skip it for single-step work. "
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
            raise ToolError(ToolErrorKind.EXECUTION_ERROR, "no task list in this context, and there will not be one -- keep track in "
                "your reply instead and carry on with the work.")

        result = await self._run(args, todos)
        # Write-through on every mutation, so a resumed session gets its list back.
        # `show` mutates nothing and skips the write; a missing store (subagents get
        # none) degrades to today's in-memory behaviour rather than failing the tool.
        if args.action != "show" and context.session_store is not None:
            await context.session_store.save_todos(
                context.session_id, [(text, str(state)) for text, state in todos.items]
            )
        return result

    async def _run(self, args: TodoInput, todos: TodoList) -> ToolResult:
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

        if args.action == "complete":
            # The reason this exists: `set` derives every state positionally from
            # `tasks`, so ticking one item off meant re-emitting all seven task strings
            # verbatim -- from a context where the original list had long since been
            # compacted away. Faced with that price the model simply stopped updating,
            # and when it finally did, it wrote a fresh list rather than the old one.
            if not todos.items:
                raise ToolError(
                    ToolErrorKind.INVALID_ARGS,
                    "there is no task list to complete items on; use action='set' first",
                )
            return _finish(todos, args.completed or [], args.in_progress)

        if args.action != "set":
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"action must be 'complete', 'set', 'clear' or 'show', got {args.action!r}",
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

        # Named before the list is replaced. A `set` that quietly drops unfinished work
        # is how a seven-item milestone list vanished mid-session with nothing in the
        # transcript to show it had ever existed.
        dropped = [
            text
            for text, state in todos.items
            if state is not TodoState.COMPLETED and text not in set(args.tasks)
        ]

        todos.items = items
        return _report(todos, dropped)


def _finish(
    todos: TodoList, completed: list[int], in_progress: int | None
) -> ToolResult:
    """Mark items done on the list that is already there, leaving the text alone."""
    done = set(completed)
    unknown = sorted(n for n in done if not 1 <= n <= len(todos.items))
    if unknown:
        raise ToolError(
            ToolErrorKind.INVALID_ARGS,
            f"no task numbered {', '.join(str(n) for n in unknown)}; "
            f"the list has {len(todos.items)} item(s)",
        )

    items: list[tuple[str, TodoState]] = []
    for index, (text, state) in enumerate(todos.items, start=1):
        if index in done:
            state = TodoState.COMPLETED
        elif index == in_progress:
            state = TodoState.IN_PROGRESS
        elif state is TodoState.IN_PROGRESS and in_progress is not None:
            # Only one thing is in progress at a time; naming a new one releases the old.
            state = TodoState.PENDING
        items.append((text, state))

    todos.items = items
    return _report(todos, [])


def _report(todos: TodoList, dropped: list[str]) -> ToolResult:
    done = sum(1 for _, state in todos.items if state is TodoState.COMPLETED)
    total = len(todos.items)
    content = f"{todos.render()}\n\n({done}/{total} complete)"
    if dropped:
        listed = "; ".join(dropped[:5]) + (" …" if len(dropped) > 5 else "")
        content += f"\n\nDropped {len(dropped)} unfinished task(s): {listed}"
    return ToolResult(
        content=content,
        display=todos.render(),
        metadata={"done": done, "total": total, "dropped": len(dropped)},
    )


register(TodoTool())
