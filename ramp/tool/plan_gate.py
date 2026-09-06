"""The one refusal plan mode's note-writing tools share.

`write_file` and `patch` both survive plan mode (``gates_itself_in_plan_mode``) and both
must refuse everything that is not a note file. Two tools enforcing one rule is exactly
how the rule drifts -- see `scripts/duplication.py`'s history -- so the check lives here
and the tools call it.
"""

from __future__ import annotations

from pathlib import Path

from ramp.error.types import ToolError, ToolErrorKind
from ramp.permission.notes import is_plan_note, note_patterns
from ramp.tool.base import ToolContext


def refuse_unless_plan_note(path: Path, shown: str, context: ToolContext) -> None:
    """Raise unless ``path`` is a note file plan mode allows writing.

    The message names the allowed patterns: the model deciding what to do next is the
    audience, and "denied" with no shape to it produces a retry, while the list produces
    a plan written to PLAN.md.
    """
    scratch = context.scratch_dir
    if scratch is not None and (path == scratch or scratch in path.parents):
        # Plan mode protects the workspace; the scratch directory is outside it.
        return
    patterns = note_patterns(context.config)
    if is_plan_note(path, context.workdir, patterns):
        return
    raise ToolError(
        ToolErrorKind.PERMISSION_DENIED,
        f"{shown} is a project file and plan mode is active. While planning you may "
        f"only write your own notes ({', '.join(patterns)}). Investigate and propose "
        "a plan; the user will approve it before anything else changes.",
    )
