"""search_files -- ripgrep-backed content and filename search."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.file.search import OutputMode, render, search_content, search_files
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register
from ramp.util.fs import PathEscapeError, resolve_in_workspace


class SearchInput(BaseModel):
    pattern: str = Field(
        description="Regular expression to search for, or a filename glob when target='files'"
    )
    path: str = Field(default=".", description="Directory to search under")
    target: str = Field(
        default="content",
        description="'content' to search inside files, 'files' to match filenames",
    )
    glob: str | None = Field(
        default=None, description="Restrict content search to matching paths, e.g. '*.py'"
    )
    output_mode: str = Field(
        default="content", description="'content', 'files' or 'count'"
    )
    context: int = Field(default=0, ge=0, le=10, description="Lines of context around matches")
    case_insensitive: bool = Field(default=False)
    limit: int = Field(default=100, ge=1, le=500)


class SearchFilesTool(ToolBase[SearchInput]):
    name = "search_files"
    description = (
        "Search file contents by regex, or find files by name glob. Backed by ripgrep, "
        "so it is fast across large trees and respects .gitignore."
    )
    toolset = "file"
    permission_action = "read"
    mutates = False
    input_model = SearchInput

    def resource_for(self, args: SearchInput) -> str | None:
        return args.path

    async def run(self, args: SearchInput, context: ToolContext) -> ToolResult:
        try:
            root = resolve_in_workspace(
                args.path, context.workdir, allow_outside=context.allow_outside_workspace
            )
        except PathEscapeError as exc:
            raise ToolError(ToolErrorKind.PERMISSION_DENIED, str(exc)) from exc

        if not root.exists():
            raise ToolError(ToolErrorKind.NOT_FOUND, f"no such path: {args.path}")

        if args.target == "files":
            outcome = await search_files(args.pattern, root, limit=args.limit)
            return ToolResult(
                content=render(outcome, OutputMode.FILES),
                metadata={"total_found": outcome.total_found, "pattern": args.pattern},
            )

        try:
            mode = OutputMode(args.output_mode)
        except ValueError:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"output_mode must be content, files or count (got {args.output_mode!r})",
            ) from None

        outcome = await search_content(
            args.pattern,
            root,
            glob=args.glob,
            mode=mode,
            limit=args.limit,
            context=args.context,
            case_insensitive=args.case_insensitive,
        )
        return ToolResult(
            content=render(outcome, mode),
            metadata={"total_found": outcome.total_found, "pattern": args.pattern},
        )


register(SearchFilesTool())
