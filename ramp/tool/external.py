"""Reading outside the workspace, by policy instead of by blanket refusal.

`external_directory` sat declared in every permission preset -- deny under `safe` and
`plan`, ask under `dev`, auto under `auto` -- and was consulted by nobody: every read
outside the workspace was hard-refused by `resolve_in_workspace` regardless of mode.
The exact half-wired shape `scripts/uncalled.py` exists to catch, invisible to it
because a preset entry is a dict key, not a method.

This wires it, for the *reading* tools only. Writes outside the workspace stay
hard-refused everywhere: the presets' `auto` would otherwise let an unattended session
write anywhere on disk, which is a far bigger decision than giving a dead key its
documented meaning. The preset comment records the scope.

One function, called by every reading tool, so the policy cannot drift between them.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolContext
from ramp.util.fs import PathEscapeError, resolve_in_workspace


async def resolve_readable(
    path: str | Path, context: ToolContext, extra_roots: Sequence[Path] = ()
) -> Path:
    """Resolve a path a tool wants to *read*, consulting policy when it escapes.

    ``context.read_roots`` -- the spill, screenshot and scratch directories -- are
    always allowed, for every reading tool: a directory the model may write to must be
    one it can list and search as well.

    Inside the workspace (or a read root) this is exactly `resolve_in_workspace` --
    the escape is never raised, the policy never consulted, no behaviour change. On
    escape, `external_directory` decides: deny under safe/plan, a prompt under dev,
    allowed under auto. The refusal names the policy, because "outside the workspace"
    alone sends the model retrying paths instead of asking the user.
    """
    roots = (*context.read_roots, *extra_roots)
    try:
        return resolve_in_workspace(
            path,
            context.workdir,
            allow_outside=context.allow_outside_workspace,
            extra_roots=roots,
        )
    except PathEscapeError as exc:
        decision = await context.permission.check(
            "external_directory", str(path), detail=str(exc)
        )
        if decision.allowed:
            return resolve_in_workspace(
                path, context.workdir, allow_outside=True, extra_roots=roots
            )
        raise ToolError(
            ToolErrorKind.PERMISSION_DENIED,
            f"{exc}. Reading outside the workspace is "
            f"{'denied' if decision.policy == 'deny' else 'not allowed'} by the "
            "external_directory permission policy in this mode.",
        ) from exc
