"""Where a tool may read and where it may write, by policy and by protection.

One function per direction, called by every file tool, so neither the policy nor the
protected-path check can drift between tools. Readers used to share `resolve_readable`
already; writers each inlined the workspace guard and the plan gate, which is exactly
the shape a shared rule drifts in.

`external_directory` sat declared in every permission preset -- deny under `safe` and
`plan`, ask under `dev`, auto under `auto` -- and was consulted by nobody: every read
outside the workspace was hard-refused by `resolve_in_workspace` regardless of mode.
`resolve_readable` wires it, for the *reading* tools only. Writes outside the workspace
stay hard-refused everywhere except the session's scratch directory: the presets'
`auto` would otherwise let an unattended session write anywhere on disk.

Protection (`ramp/permission/protected.py`) is checked here, before the permission
manager ever sees the request, so a rule cannot lift it. The registry comes from the
context; a context nobody configured gets the defaults, never nothing.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import cache
from pathlib import Path

from ramp.error.types import ToolError, ToolErrorKind
from ramp.permission import protected
from ramp.tool.base import ToolContext
from ramp.tool.plan_gate import refuse_unless_plan_note
from ramp.util.fs import PathEscapeError, resolve_in_workspace


@cache
def _default_protection() -> protected.ProtectedPaths:
    return protected.build()


def protection_for(context: ToolContext) -> protected.ProtectedPaths:
    """The registry this context answers to: its own, or the defaults."""
    registry: protected.ProtectedPaths | None = context.protected
    return registry if registry is not None else _default_protection()


def _refuse_if_protected(path: Path, mode: protected.Mode, shown: str, context: ToolContext) -> None:
    refusal = protection_for(context).refusal(path, mode, workdir=context.workdir)
    if refusal is not None:
        raise ToolError(ToolErrorKind.PERMISSION_DENIED, f"{shown}: {refusal}")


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
        resolved = resolve_in_workspace(
            path,
            context.workdir,
            allow_outside=context.allow_outside_workspace,
            extra_roots=roots,
        )
    except PathEscapeError as exc:
        decision = await context.permission.check(
            "external_directory", str(path), detail=str(exc), session_id=context.session_id
        )
        if not decision.allowed:
            raise ToolError(
                ToolErrorKind.PERMISSION_DENIED,
                f"{exc}. Reading outside the workspace is "
                f"{'denied' if decision.policy == 'deny' else 'not allowed'} by the "
                "external_directory permission policy in this mode.",
            ) from exc
        resolved = resolve_in_workspace(
            path, context.workdir, allow_outside=True, extra_roots=roots
        )
    _refuse_if_protected(resolved, "read", str(path), context)
    return resolved


def resolve_writable(path: str | Path, context: ToolContext) -> Path:
    """Resolve a path a tool wants to *write*: the workspace guard, then protection,
    then the plan gate, in that order.

    Order matters for the message the model reads: a path outside the workspace is
    told so before anything else, and a plan-mode refusal names the note patterns
    only for files that could otherwise have been written.
    """
    try:
        resolved = resolve_in_workspace(
            path,
            context.workdir,
            allow_outside=context.allow_outside_workspace,
            extra_roots=context.write_roots,
        )
    except PathEscapeError as exc:
        raise ToolError(ToolErrorKind.PERMISSION_DENIED, str(exc)) from exc
    _refuse_if_protected(resolved, "write", str(path), context)
    if context.read_only:
        refuse_unless_plan_note(resolved, str(path), context)
    return resolved
