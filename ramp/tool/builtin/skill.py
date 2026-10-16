"""skill -- read a procedure from the skill library."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register


class SkillInput(BaseModel):
    action: str = Field(default="view", description="'view' to read one, 'list' to search")
    name: str | None = Field(default=None, description="Skill name, for action='view'")
    query: str | None = Field(
        default=None, description="Filter for action='list'; omit to list everything"
    )


class SkillTool(ToolBase[SkillInput]):
    name = "skill"
    description = (
        "Read a procedure from the skill library listed in the system prompt. Load a "
        "skill BEFORE doing the thing it describes, not after it goes wrong -- a skill "
        "usually knows the exact flags, the step people forget, and why the obvious "
        "approach fails here. Use action='list' to search when you need more than the "
        "one-line summaries."
    )
    toolset = "planning"
    # Reading a skill changes nothing, so this survives plan mode and `--tools readonly`,
    # and subagents can use it. `skill_write` is a separate tool for exactly that reason.
    mutates = False
    permission_action = "read"
    input_model = SkillInput

    async def run(self, args: SkillInput, context: ToolContext) -> ToolResult:
        manager = context.skills
        if manager is None:
            raise ToolError(ToolErrorKind.EXECUTION_ERROR, "no skill library in this context, and none will load -- proceed without a "
                "skill rather than retrying.")

        if args.action == "list":
            return self._list(manager, args.query or "")
        if args.action != "view":
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"action must be 'view' or 'list', got {args.action!r}",
            )
        if not args.name:
            raise ToolError(ToolErrorKind.INVALID_ARGS, "name is required for action='view'")

        skill = manager.get(args.name)
        if skill is None:
            available = ", ".join(s.name for s in manager.load()) or "none"
            raise ToolError(
                ToolErrorKind.NOT_FOUND,
                f"no skill named {args.name!r}. Available: {available}",
            )

        body = skill.render()
        # Skill bodies are long -- the corpora run to 500 lines at the 90th percentile --
        # so reuse the spill store rather than truncating away the half that matters.
        # Pass the live ceiling: `should_spill()` defaults to SPILL_THRESHOLD, which
        # silently ignored `tool.max_result_chars`.
        store = context.output_store
        limit = context.max_result_chars
        if store is not None and store.should_spill(body, limit):
            body = store.spill(body, tool="skill", limit=limit)

        return ToolResult(
            content=body,
            paths=[str(skill.path)] if skill.path else [],
            metadata={"skill": skill.name, "lines": skill.content.count("\n") + 1},
        )

    def _list(self, manager: object, query: str) -> ToolResult:
        found = manager.matching(query)  # type: ignore[attr-defined]
        if not found:
            return ToolResult(
                content=f"[no skill matching {query!r}]" if query else "[no skills]",
                metadata={"matched": 0},
            )
        lines = [f"{s.name} — {s.description}" if s.description else s.name for s in found]
        return ToolResult(content="\n".join(lines), metadata={"matched": len(found)})


register(SkillTool())
