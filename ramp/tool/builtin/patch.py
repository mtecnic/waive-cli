"""patch -- targeted find-and-replace within an existing file."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.error.types import StaleContentError, ToolError, ToolErrorKind
from ramp.file.patch import PatchError, Strategy, apply_patch
from ramp.file.write import write_text
from ramp.tool.access import resolve_writable
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register
from ramp.util.fs import TextForm

MAX_DIFF_CHARS = 4000


class Edit(BaseModel):
    old_string: str = Field(description="Exact text to replace, with enough context to be unique")
    new_string: str = Field(description="Replacement text")
    replace_all: bool = Field(default=False)


class PatchInput(BaseModel):
    path: str = Field(description="File to edit")
    old_string: str = Field(
        default="",
        description=(
            "Exact text to replace, copied from the file including its indentation. "
            "Include enough surrounding context to identify it uniquely."
        ),
    )
    new_string: str = Field(default="", description="Replacement text")
    replace_all: bool = Field(
        default=False, description="Replace every occurrence instead of requiring a unique match"
    )
    edits: list[Edit] | None = Field(
        default=None,
        description=(
            "Several edits to the same file, applied in order; if one fails, none apply. "
            "Prefer this over several patch calls."
        ),
    )


class PatchTool(ToolBase[PatchInput]):
    name = "patch"
    description = (
        "Replace text in a file. `old_string` must match the file content; small "
        "whitespace differences are tolerated. Fails rather than guessing when the "
        "text appears more than once. For several changes to ONE file, pass `edits` "
        "-- a list of {old_string, new_string} applied atomically in one call."
    )
    toolset = "file"
    permission_action = "edit"
    input_model = PatchInput
    # Offered while planning, but only for the note files in `permission.plan_notes` --
    # see write_file, which carries the same gate for the same reason.
    gates_itself_in_plan_mode = True

    def resource_for(self, args: PatchInput) -> str | None:
        return args.path

    async def run(self, args: PatchInput, context: ToolContext) -> ToolResult:
        path = resolve_writable(args.path, context)

        if not path.exists():
            raise ToolError(
                ToolErrorKind.NOT_FOUND,
                f"no such file: {args.path}. Use write_file to create it.",
            )
        if path.is_dir():
            raise ToolError(ToolErrorKind.INVALID_ARGS, f"{args.path} is a directory")

        raw = path.read_bytes()

        # Content that changed since the agent saw it is refused outright: its picture
        # of the file is wrong. Content it never saw is a weaker case -- see `blind`.
        unread: str | None = None
        if context.file_state is not None:
            if not context.file_state.has_seen(path):
                unread = (
                    f"read {args.path} before editing it, so the edit applies to its "
                    "current content"
                )
            try:
                context.file_state.assert_current(path, raw)
            except StaleContentError as exc:
                raise ToolError(ToolErrorKind.EXECUTION_ERROR, str(exc), source=exc) from exc

        form = TextForm.detect(raw)
        text = form.decode(raw)

        # An edit whose target lies wholly OUTSIDE what was rendered is an edit
        # against text the model never saw -- 3 of 9 real not-found errors were
        # exactly this shape (a ranged read of 11% of the file, then a patch of the
        # rest from memory). Locate the first edit's target; if it exists in the file
        # but every occurrence is outside the seen ranges, say so instead of letting
        # the fuzzy matcher fail with a bare not-found.
        if context.file_state is not None and args.old_string and unread is None:
            first_line = _line_of(text, args.old_string)
            if first_line is not None:
                span = args.old_string.count("\n")
                if not context.file_state.has_seen_lines(
                    path, first_line, first_line + span
                ):
                    unread = (
                        f"the target text sits at line {first_line}, which was not in "
                        f"any range you read of {args.path}. Read that region first "
                        "so the edit applies to what is actually there."
                    )

        # One list of edits either way: the single-edit fields become a batch of one,
        # so there is exactly one application path (invariant: one shared splice).
        if args.edits:
            if args.old_string or args.new_string:
                raise ToolError(
                    ToolErrorKind.INVALID_ARGS,
                    "pass either old_string/new_string or edits, not both",
                )
            batch = args.edits
        else:
            if not args.old_string:
                raise ToolError(
                    ToolErrorKind.INVALID_ARGS,
                    "old_string is required (or pass `edits` for a batch)",
                )
            batch = [Edit(old_string=args.old_string, new_string=args.new_string,
                          replace_all=args.replace_all)]

        # All edits are applied to the in-memory text in order; the file is written
        # once at the end, so a failure at edit N of M leaves it byte-identical --
        # the same guarantee the single edit has always had, extended to the batch.
        results = []
        applied = 0
        try:
            for edit in batch:
                result = apply_patch(
                    text,
                    edit.old_string,
                    edit.new_string,
                    replace_all=edit.replace_all,
                    path=args.path,
                )
                text = result.text
                results.append(result)
                applied += 1
        except PatchError as exc:
            # The file is untouched on every failure path.
            where = f" (edit {applied + 1} of {len(batch)}; nothing was applied)" if len(batch) > 1 else ""
            raise ToolError(
                ToolErrorKind.INVALID_ARGS, f"{exc}{where}", source=exc
            ) from exc
        result = results[-1]

        # Unseen text may be edited only by quoting it exactly, once: then the model's
        # picture of it is provably right, and refusing cost a round to read what it
        # already had -- 4 of patch's 18 failures in a month. Anything looser against
        # unseen text is a guess the matcher would be completing, so it is refused.
        if unread is not None and any(r.strategy is not Strategy.EXACT for r in results):
            raise ToolError(ToolErrorKind.INVALID_ARGS, unread)

        outcome = write_text(path, text, form=form)

        if context.file_state is not None:
            context.file_state.record(path, path.read_bytes())

        replacements = sum(r.replacements for r in results)
        strategies = {r.strategy.value for r in results}
        note = "" if strategies == {"exact"} else f" (matched by {', '.join(sorted(strategies - {'exact'}) or strategies)})"
        plural = "" if replacements == 1 else "s"
        edits_note = f" across {len(results)} edits" if len(results) > 1 else ""
        message = f"patched {args.path}: {replacements} replacement{plural}{edits_note}{note}"
        if any(r.reindented for r in results):
            message += "\n\nThe replacement was re-indented to match the file."
        if unread is not None:
            message += (
                "\n\nApplied without a read of that text: it matched exactly, once. "
                "The diff below is what changed."
            )

        if outcome.issue is not None:
            message += f"\n\nWARNING: {outcome.issue.describe()}"

        diff = "\n".join(r.diff for r in results if r.diff)
        if len(diff) > MAX_DIFF_CHARS:
            diff = diff[:MAX_DIFF_CHARS] + "\n[diff truncated]"

        return ToolResult(
            content=f"{message}\n\n{diff}",
            display=diff,
            paths=[str(path)],
            metadata={"strategy": result.strategy.value},
        )


register(PatchTool())


def _line_of(text: str, needle: str) -> int | None:
    """1-based line of the first occurrence of ``needle``, or None."""
    index = text.find(needle)
    if index < 0:
        return None
    return text.count("\n", 0, index) + 1
