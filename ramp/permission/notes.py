"""Which files plan mode may still write.

Plan mode's guarantee is about the *project*: nothing the user owns changes until the
plan is approved. The agent's own bookkeeping -- the plan file it is producing, a devlog,
a running log -- is not the project, and a planning agent that cannot write its plan down
ends a long investigation holding everything in context and nothing on disk.

So `write_file` and `patch` survive plan mode for exactly the paths matched here, and
refuse everything else themselves. The patterns come from `permission.plan_notes`; the
default list is agent bookkeeping only, and the test for adding to it is "does deleting
this lose user work?".
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ramp.config.schema import DEFAULT_PLAN_NOTES
from ramp.permission.rules import match_path


def note_patterns(config: Any) -> tuple[str, ...]:
    """The configured patterns, or the defaults when no config is reachable."""
    permission = getattr(config, "permission", None)
    patterns = getattr(permission, "plan_notes", None)
    return tuple(patterns) if patterns is not None else DEFAULT_PLAN_NOTES


def is_plan_note(path: Path, workdir: Path, patterns: tuple[str, ...]) -> bool:
    """True when ``path`` is agent bookkeeping that plan mode allows writing.

    Matched on the workdir-relative path, so ``**/PLAN.md`` means the same thing whatever
    the model passed -- absolute, relative, or dotted. A path outside the workdir is never
    a note: the workspace guard refuses it anyway, and a carve-out must not be the one
    place that forgets to.
    """
    try:
        relative = path.resolve().relative_to(Path(workdir).resolve())
    except ValueError:
        return False
    return any(match_path(str(relative), pattern) for pattern in patterns)
