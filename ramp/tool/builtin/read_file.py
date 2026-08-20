"""read_file -- paginated file reads."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.file.documents import MissingDependency, extract, is_document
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
        "`offset`. Prefer reading a specific range over the whole file for large files. "
        "Word, Excel, PowerPoint and RTF files are converted to text so they can be "
        "read; the conversion is one-way, so they cannot then be edited."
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
                args.path,
                context.workdir,
                allow_outside=context.allow_outside_workspace,
                extra_roots=context.read_roots,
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

        # Office formats are binary but not opaque. Extracting their text is strictly
        # additive: every one of these previously stopped at "appears to be a binary
        # file" with nowhere to go.
        converted = False
        if is_document(path):
            try:
                text = extract(path, raw)
            except MissingDependency as exc:
                raise ToolError(ToolErrorKind.EXECUTION_ERROR, str(exc)) from exc
            except Exception as exc:
                raise ToolError(
                    ToolErrorKind.EXECUTION_ERROR,
                    f"could not read {args.path} as a document: {exc}",
                ) from exc
            converted = True
            if not text.strip():
                # An office file with no extractable text still parsed fine. Saying so
                # beats rendering a banner over a single empty numbered line.
                return ToolResult(
                    content=(
                        f"[{args.path} parsed as {path.suffix.lstrip('.')} but contains "
                        "no extractable text -- it may be images or charts only]"
                    ),
                    paths=[str(path)],
                    metadata={"total_lines": 0, "shown": 0, "converted": True},
                )
        elif b"\x00" in raw[:8192]:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"{args.path} appears to be a binary file ({len(raw)} bytes)",
            )
        else:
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

        if converted:
            rendered = (
                f"[text extracted from {path.suffix.lstrip('.')}; "
                "the file itself is binary and cannot be edited]\n" + rendered
            )

        shown_to = start + len(window)
        if shown_to < total:
            rendered += (
                f"\n\n[showing lines {args.offset}-{shown_to} of {total}. "
                f"Continue with offset={shown_to + 1}.]"
            )

        # Record what the model has seen so an edit can detect a stale base. Never for
        # a converted document: `patch` gates edits on having seen the file and has no
        # binary check of its own, so recording one would let an edit write plain text
        # over the archive.
        if context.file_state is not None and not converted:
            context.file_state.record(path, raw)

        return ToolResult(
            content=rendered or "[file is empty]",
            paths=[str(path)],
            metadata={"total_lines": total, "shown": len(window), "converted": converted},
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
