"""session_search -- full-text search across past conversations."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register


class SessionSearchInput(BaseModel):
    query: str = Field(description="Words to search for across previous sessions")
    limit: int = Field(default=10, ge=1, le=50)
    this_session_only: bool = Field(default=False)


class SessionSearchTool(ToolBase[SessionSearchInput]):
    name = "session_search"
    description = (
        "Search earlier conversations, across every project on this machine. Useful "
        "when the user refers to something discussed before, or to recall how a problem "
        "was solved previously. Set this_session_only to stay inside the current "
        "conversation."
    )
    toolset = "memory"
    permission_action = "read"
    mutates = False
    input_model = SessionSearchInput

    async def run(self, args: SessionSearchInput, context: ToolContext) -> ToolResult:
        store = context.session_store
        if store is None:
            raise ToolError(ToolErrorKind.EXECUTION_ERROR, "session history is not available in this context and will not become "
                "available -- work from what is in the conversation.")

        hits = await store.search(
            args.query,
            limit=args.limit,
            session_id=context.session_id if args.this_session_only else None,
        )
        # Set on both paths. `presentation._search` reads `pattern` and `total_found`,
        # and a search that found nothing is exactly when the count is worth showing --
        # without it the transcript line falls back to the bare tool name.
        metadata = {"pattern": args.query, "total_found": len(hits)}

        if not hits:
            return ToolResult(
                content=f"[no earlier messages matching {args.query!r}]",
                metadata=metadata,
            )

        lines = []
        for hit in hits:
            when = hit.created_at.strftime("%Y-%m-%d %H:%M")
            title = hit.session_title or hit.session_id[:8]
            lines.append(f"{when}  [{title}]  {hit.role.value}: {hit.snippet}")
        return ToolResult(content="\n".join(lines), metadata=metadata)


register(SessionSearchTool())
