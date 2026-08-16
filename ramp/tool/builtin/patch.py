"""patch -- targeted find-and-replace within an existing file."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ramp.error.types import StaleContentError, ToolError, ToolErrorKind
from ramp.file.patch import PatchError, apply_patch
from ramp.file.write import write_text
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register
from ramp.util.fs import PathEscapeError, TextForm, resolve_in_workspace

MAX_DIFF_CHARS = 4000


class PatchInput(BaseModel):
    path: str = Field(description="File to edit")
    old_string: str = Field(
        description=(
            "Exact text to replace, copied from the file including its indentation. "
            "Include enough surrounding context to identify it uniquely."
        )
    )
    new_string: str = Field(description="Replacement text")
    replace_all: bool = Field(
        default=False, description="Replace every occurrence instead of requiring a unique match"
    )


class PatchTool(ToolBase[PatchInput]):
    name = "patch"
    description = (
        "Replace a specific piece of text in a file. `old_string` must match the file "
        "content; small whitespace differences are tolerated. Fails rather than "
        "guessing when the text appears more than once."
    )
    toolset = "file"
    permission_action = "edit"
    input_model = PatchInput

    def resource_for(self, args: PatchInput) -> str | None:
        return args.path

    async def run(self, args: PatchInput, context: ToolContext) -> ToolResult:
        try:
            path = resolve_in_workspace(
                args.path, context.workdir, allow_outside=context.allow_outside_workspace
            )
        except PathEscapeError as exc:
            raise ToolError(ToolErrorKind.PERMISSION_DENIED, str(exc)) from exc

        if not path.exists():
            raise ToolError(
                ToolErrorKind.NOT_FOUND,
                f"no such file: {args.path}. Use write_file to create it.",
            )
        if path.is_dir():
            raise ToolError(ToolErrorKind.INVALID_ARGS, f"{args.path} is a directory")

        raw = path.read_bytes()

        # Refuse to edit content the agent has not seen, and content that changed
        # since it saw it. Both would apply an edit to text the model never read.
        if context.file_state is not None:
            if not context.file_state.has_seen(path):
                raise ToolError(
                    ToolErrorKind.INVALID_ARGS,
                    f"read {args.path} before editing it, so the edit applies to its "
                    "current content",
                )
            try:
                context.file_state.assert_current(path, raw)
            except StaleContentError as exc:
                raise ToolError(ToolErrorKind.EXECUTION_ERROR, str(exc), source=exc) from exc

        form = TextForm.detect(raw)
        text = form.decode(raw)

        try:
            result = apply_patch(
                text,
                args.old_string,
                args.new_string,
                replace_all=args.replace_all,
                path=args.path,
            )
        except PatchError as exc:
            # The file is untouched on every failure path.
            raise ToolError(ToolErrorKind.INVALID_ARGS, str(exc), source=exc) from exc

        outcome = write_text(path, result.text, form=form)

        if context.file_state is not None:
            context.file_state.record(path, path.read_bytes())

        note = "" if result.strategy.value == "exact" else f" (matched by {result.strategy.value})"
        plural = "" if result.replacements == 1 else "s"
        message = f"patched {args.path}: {result.replacements} replacement{plural}{note}"

        if outcome.issue is not None:
            message += f"\n\nWARNING: {outcome.issue.describe()}"

        diff = result.diff
        if len(diff) > MAX_DIFF_CHARS:
            diff = diff[:MAX_DIFF_CHARS] + "\n[diff truncated]"

        return ToolResult(
            content=f"{message}\n\n{diff}",
            display=result.diff,
            paths=[str(path)],
            metadata={"strategy": result.strategy.value},
        )


register(PatchTool())
