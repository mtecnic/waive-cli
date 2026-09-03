"""read_file -- paginated file reads."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.file.documents import MissingDependency, extract, is_document
from ramp.file.notebook import looks_like_notebook, render_notebook
from ramp.file.skeleton import number_line, render_skeleton
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.external import resolve_readable
from ramp.tool.registry import register
from ramp.util.fs import TextForm

DEFAULT_LIMIT = 500


class ReadFileInput(BaseModel):
    path: str = Field(description="Path to the file, absolute or relative to the workspace")
    offset: int = Field(default=1, ge=1, description="First line to return, 1-indexed")
    limit: int = Field(
        default=DEFAULT_LIMIT, ge=1, le=5000, description="Maximum number of lines to return"
    )


class ReadFileTool(ToolBase[ReadFileInput]):
    name = "read_file"
    # The wording below is data, not style. Across 9,558 recorded tool calls the model
    # routed 1,316 ranged reads through `sed -n 'A,Bp'` (median range: 16 lines, 99%
    # under 120) -- mostly `grep -n` + `sed` composed in one shell call to save a round
    # trip. What that habit silently costs is line numbers: sed output has none, and
    # numbers are what `patch` anchors and the skeleton's elided ranges key on. So the
    # description leads with the ranged form and names the number advantage outright.
    description = (
        "Read a range of a text file: `offset` + `limit` return exactly the lines you "
        "ask for, each with its real line number -- prefer this over shell "
        "`sed -n`/`cat`, whose output has no numbers to anchor edits on. Reads the "
        "whole file when no range is given. PDF, Word, Excel, PowerPoint and RTF files "
        "are converted to text so they can be read; the conversion is one-way, so they "
        "cannot then be edited."
    )
    toolset = "file"
    permission_action = "read"
    mutates = False
    input_model = ReadFileInput

    def resource_for(self, args: ReadFileInput) -> str | None:
        return args.path

    async def run(self, args: ReadFileInput, context: ToolContext) -> ToolResult:
        path = await resolve_readable(args.path, context, extra_roots=context.read_roots)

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
                f"{args.path} is a directory; use list_dir to list its contents",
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
        elif (kind := _image_kind(raw)) is not None:
            # An image is not a refusal -- it is something to LOOK at. The result
            # vouches for the path via `images`, which is the only way tool output
            # gets a picture attached; the marker line in content is the anchor the
            # send site replaces. Magic-sniffed, never extension-trusted: a .png full
            # of text is text, and a mislabelled real image is still an image. The
            # file-state cache deliberately does not record it -- patch must never
            # edit what was viewed as pixels.
            return ToolResult(
                content=(
                    f"[image: {path}]\n"
                    f"[{args.path}: {kind}, {len(raw)} bytes -- attached for viewing]"
                ),
                paths=[str(path)],
                images=[str(path)],
                metadata={"image": kind, "bytes": len(raw)},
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

        # A big .py read with no explicit window becomes a skeleton: every signature,
        # bookended bodies, elision markers naming the skipped ranges -- with true file
        # line numbers, so any number shown here works directly as a read offset or an
        # edit anchor. Head-and-tail is the right sample for a log and exactly the wrong
        # one for source, where the middle is the code. An asked-for range is honoured
        # verbatim: the model requesting lines gets lines.
        asked_range = bool({"offset", "limit"} & args.model_fields_set)
        estimated = len(text) + 7 * total  # 7 ≈ the "%6d\t" prefix per line

        # A big notebook read with no explicit window becomes a cell view: source in
        # full, outputs trimmed, base64 blobs reduced to a line naming what was elided
        # -- one executed plot cell is megabytes of JSON in which the code is a
        # rounding error. Unlike the skeleton below, the rendered lines are NOT file
        # lines (notebook source lives inside JSON string escaping), so the view is
        # unnumbered, file state is deliberately not recorded, and the header says to
        # read the raw JSON with a range before editing.
        if (
            not asked_range
            and not converted
            and path.suffix == ".ipynb"
            and estimated > context.max_result_chars
            and looks_like_notebook(text)
        ):
            rendered_nb = render_notebook(text)
            if rendered_nb is not None and len(rendered_nb) <= context.max_result_chars:
                header = (
                    f"[notebook view of {args.path}: {total} lines of JSON rendered as "
                    "cells, outputs trimmed. This view has no file line numbers -- "
                    "before editing, read the raw JSON with "
                    f"read_file(path='{args.path}', offset=N, limit=M).]"
                )
                return ToolResult(
                    content=f"{header}\n{rendered_nb}",
                    paths=[str(path)],
                    metadata={"notebook": True, "total_lines": total, "shown": 0},
                )

        if (
            not asked_range
            and not converted
            and path.suffix == ".py"
            and estimated > context.max_result_chars
        ):
            skeleton = render_skeleton(text)
            if skeleton is not None and len(skeleton) <= context.max_result_chars:
                if context.file_state is not None:
                    context.file_state.record(path, raw)
                header = (
                    f"[skeleton of {args.path}: {total} lines. Line numbers are real "
                    "file line numbers and are authoritative -- use them directly as "
                    "edit anchors. Read any elided range with "
                    f"read_file(path='{args.path}', offset=N, limit=M).]"
                )
                shown = sum(1 for line in skeleton.split("\n") if "\t" in line)
                return ToolResult(
                    content=f"{header}\n{skeleton}",
                    paths=[str(path)],
                    metadata={"skeleton": True, "total_lines": total, "shown": shown},
                )

        start = args.offset - 1
        if start >= total and total > 0:
            raise ToolError(
                ToolErrorKind.INVALID_ARGS,
                f"offset {args.offset} is past the end of {args.path} ({total} lines)",
            )

        window = lines[start : start + args.limit]
        # Spill artefacts are ALREADY rendered text (numbered, formatted). Numbering
        # them again produced double-numbered lines and a re-read that was larger
        # than the original -- an infinite regress. Raw passthrough for those.
        in_spill = _in_output_store(path, context)
        if in_spill:
            rendered = "\n".join(window)
        else:
            rendered = "\n".join(
                number_line(start + index + 1, line) for index, line in enumerate(window)
            )

        if converted:
            rendered = (
                f"[text extracted from {path.suffix.lstrip('.')}; "
                "the file itself is binary and cannot be edited]\n" + rendered
            )

        shown_to = start + len(window)
        # A remainder of a couple of lines earns no ceremony: 89% of these notices
        # were never followed up, and "continue for the last line" is pure noise
        # that trains the model to ignore the ones that matter.
        if shown_to < total - 3:
            rendered += (
                f"\n\n[showing lines {args.offset}-{shown_to} of {total}. "
                f"Continue with offset={shown_to + 1}.]"
            )
        elif shown_to < total:
            rendered += f"\n\n[{total - shown_to} more line(s) past this window]"

        # Record what the model has seen so an edit can detect a stale base. Never for
        # a converted document: `patch` gates edits on having seen the file and has no
        # binary check of its own, so recording one would let an edit write plain text
        # over the archive.
        if context.file_state is not None and not converted:
            shown_range = None if len(window) >= total else (start + 1, start + len(window))
            context.file_state.record(path, raw, shown=shown_range)

        return ToolResult(
            content=rendered or "[file is empty]",
            paths=[str(path)],
            metadata={"total_lines": total, "shown": len(window), "converted": converted},
        )


#: Magic numbers for the formats vision endpoints accept. Sniffed, never inferred
#: from the suffix.
_IMAGE_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
)


def _image_kind(raw: bytes) -> str | None:
    for magic, kind in _IMAGE_MAGIC:
        if raw.startswith(magic):
            return kind
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    return None


def _in_output_store(path: Path, context: ToolContext) -> bool:
    store = context.output_store
    if store is None:
        return False
    try:
        return path.resolve().is_relative_to(Path(store.directory).resolve())
    except (OSError, ValueError):
        return False


def _relative(path: Path, workdir: Path) -> str:
    try:
        return str(path.relative_to(workdir))
    except ValueError:
        return ""


register(ReadFileTool())
