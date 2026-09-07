"""skill_write -- record a procedure worth keeping.

Separate from `skill` on purpose. `ToolRegistry.available()` filters on `mutates` at the
*tool* level, so a single tool with both read and write actions would be withheld
entirely in plan mode and under `--tools readonly` -- taking reading down with writing.
Split, the reader survives both and the writer is withheld by machinery that already
exists, rather than by new gating invented here.

Writes land in the profile skills directory. Never the packaged set: those ship with
ramp and an upgrade would overwrite them.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.context.skills import MAX_DESCRIPTION, NAME_PATTERN
from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register

MAX_BODY_CHARS = 40_000


class SkillWriteInput(BaseModel):
    name: str = Field(description="Skill name: lowercase, digits, hyphens or underscores")
    description: str = Field(
        description="Under 160 characters; the first sentence is what the index shows"
    )
    body: str = Field(description="The markdown body, without frontmatter")
    action: str = Field(default="create", description="'create' a new skill or 'patch' an existing one")


class SkillWriteTool(ToolBase[SkillWriteInput]):
    name = "skill_write"
    description = (
        "Save a procedure as a skill so it survives this conversation. Worth doing when "
        "you worked something out that was not obvious and would be needed again: the "
        "exact invocation, the pitfall, the ordering that matters. Structure it as When "
        "to use, then numbered steps with exact commands, then Pitfalls and how to "
        "verify. Do not record task progress -- that is what `memory` and the task list "
        "are for."
    )
    toolset = "planning"
    mutates = True
    permission_action = "write"
    input_model = SkillWriteInput

    async def run(self, args: SkillWriteInput, context: ToolContext) -> ToolResult:
        directory = context.skills_dir
        if directory is None:
            raise ToolError(
                ToolErrorKind.EXECUTION_ERROR, "no writable skill directory in this context"
            )

        name = args.name.strip().lower()
        if not NAME_PATTERN.match(name):
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"name must be lowercase letters, digits, '-' or '_'; got {args.name!r}",
            )

        description = " ".join(args.description.split())
        if not description:
            raise ToolError(ToolErrorKind.INVALID_ARGS, "description is required")
        if len(description) > MAX_DESCRIPTION:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"description must be at most {MAX_DESCRIPTION} characters "
                f"({len(description)} given) -- it has to fit the skill index",
            )

        body = args.body.strip()
        if not body:
            raise ToolError(ToolErrorKind.INVALID_ARGS, "body is required")
        if len(body) > MAX_BODY_CHARS:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"body is {len(body)} characters; the cap is {MAX_BODY_CHARS}",
            )

        path = directory / f"{name}.md"
        existing = path.is_file()
        if args.action == "create" and existing:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"{name} already exists -- use action='patch' to replace it",
            )
        if args.action == "patch" and not existing:
            raise ToolError(ToolErrorKind.NOT_FOUND, f"no skill named {name} to patch")
        if args.action not in ("create", "patch"):
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"action must be 'create' or 'patch', got {args.action!r}",
            )

        directory.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n",
            encoding="utf-8",
        )

        # The manager caches on directory mtime, so the new skill shows up in the next
        # listing without anything else being told about it.
        verb = "updated" if existing else "wrote"
        return ToolResult(
            content=f"{verb} skill {name} ({len(body)} chars)\n{path}",
            paths=[str(path)],
            metadata={"skill": name, "created": not existing},
        )


register(SkillWriteTool())
