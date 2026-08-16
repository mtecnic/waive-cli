"""read_file -- paginated file reads."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register
from ramp.util.fs import PathEscapeError, TextForm, resolve_in_workspace

MAX_LINE_CHARS = 2000
DEFAULT_LIMIT = 500


class ReadFileInput(BaseModel):
    path: str = Field(description="Path to the file, absolute or relative to the workspace")
    offset: int = Field(default=1, ge=1, description="First line to return, 1-indexed")
    limit: int = Field(
        default=DEFAULT_LIMIT, ge=1, le=5000, description="Maximum number of lines to return"
    )


class ReadFileTool(ToolBase[ReadFileInput]):
    name = "read_file"
    description = (
        "Read a text file with line numbers. Returns at most `limit` lines starting at "
        "`offset`. Prefer reading a specific range over the whole file for large files."
    )
    toolset = "file"
    permission_action = "read"
    mutates = False
    input_model = ReadFileInput

    def resource_for(self, args: ReadFileInput) -> str | None:
        return args.path

    async def run(self, args: ReadFileInput, context: ToolContext) -> ToolResult:
        try:
            path = resolve_in_workspace(
                args.path, context.workdir, allow_outside=context.allow_outside_workspace
            )
        except PathEscapeError as exc:
            raise ToolError(ToolErrorKind.PERMISSION_DENIED, str(exc)) from exc

        if context.ignore is not None:
            relative = _relative(path, context.workdir)
            if relative and context.ignore.matches(relative):
                raise ToolError(
                    ToolErrorKind.PERMISSION_DENIED,
                    f"{args.path} is excluded by .rampignore",
                )

        if not path.exists():
            raise ToolError(ToolErrorKind.NOT_FOUND, f"no such file: {args.path}")
        if path.is_dir():
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"{args.path} is a directory; use search_files to list its contents",
            )

        raw = path.read_bytes()
        if b"\x00" in raw[:8192]:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"{args.path} appears to be a binary file ({len(raw)} bytes)",
            )

        form = TextForm.detect(raw)
        text = form.decode(raw)
        lines = text.split("\n")
        # A trailing newline yields a final empty element that is not a real line.
        if lines and lines[-1] == "" and text.endswith("\n"):
            lines.pop()

        total = len(lines)
        start = args.offset - 1
        if start >= total and total > 0:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"offset {args.offset} is past the end of {args.path} ({total} lines)",
            )

        window = lines[start : start + args.limit]
        rendered = "\n".join(
            f"{start + index + 1:6d}\t{_clip(line)}" for index, line in enumerate(window)
        )

        shown_to = start + len(window)
        if shown_to < total:
            rendered += (
                f"\n\n[showing lines {args.offset}-{shown_to} of {total}. "
                f"Continue with offset={shown_to + 1}.]"
            )

        # Record what the model has seen so an edit can detect a stale base.
        if context.file_state is not None:
            context.file_state.record(path, raw)

        return ToolResult(
            content=rendered or "[file is empty]",
            paths=[str(path)],
            metadata={"total_lines": total, "shown": len(window)},
        )


def _relative(path: Path, workdir: Path) -> str:
    try:
        return str(path.relative_to(workdir))
    except ValueError:
        return ""


def _clip(line: str) -> str:
    if len(line) <= MAX_LINE_CHARS:
        return line
    return f"{line[:MAX_LINE_CHARS]}… [line truncated, {len(line)} chars]"


register(ReadFileTool())
