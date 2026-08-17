"""list_dir -- directory listing."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from ramp.error.types import ToolError, ToolErrorKind
from ramp.tool.base import ToolBase, ToolContext, ToolResult
from ramp.tool.registry import register
from ramp.util.fs import PathEscapeError, resolve_in_workspace

# Directories that are almost never what the agent wants to see listed.
NOISE = frozenset(
    {
        ".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache",
        ".pytest_cache", ".ruff_cache", "dist", "build", ".tox", ".idea",
    }
)


class ListDirInput(BaseModel):
    path: str = Field(default=".", description="Directory to list, relative to the workspace")
    all: bool = Field(default=False, description="Include hidden files and build artefacts")


class ListDirTool(ToolBase[ListDirInput]):
    name = "list_dir"
    description = (
        "List the contents of a directory. Directories are marked with a trailing "
        "slash. Build artefacts and VCS directories are hidden unless `all` is set."
    )
    toolset = "file"
    permission_action = "read"
    mutates = False
    input_model = ListDirInput

    def resource_for(self, args: ListDirInput) -> str | None:
        return args.path

    async def run(self, args: ListDirInput, context: ToolContext) -> ToolResult:
        try:
            directory = resolve_in_workspace(
                args.path, context.workdir, allow_outside=context.allow_outside_workspace
            )
        except PathEscapeError as exc:
            raise ToolError(ToolErrorKind.PERMISSION_DENIED, str(exc)) from exc

        if not directory.exists():
            raise ToolError(ToolErrorKind.NOT_FOUND, f"no such directory: {args.path}")
        if not directory.is_dir():
            raise ToolError(
                ToolErrorKind.INVALID_ARGS, f"{args.path} is a file, not a directory"
            )

        entries = sorted(
            directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())
        )
        rows: list[str] = []
        hidden = 0

        for entry in entries:
            if not args.all and (entry.name.startswith(".") or entry.name in NOISE):
                hidden += 1
                continue
            rows.append(f"{entry.name}/" if entry.is_dir() else f"{entry.name}  {_size(entry)}")

        if not rows:
            body = "[empty]" if not hidden else f"[no visible entries; {hidden} hidden]"
        else:
            body = "\n".join(rows)
            if hidden:
                body += f"\n\n[{hidden} hidden entr{'y' if hidden == 1 else 'ies'}; set all=true to show]"

        # The counts exist here as locals; without them the UI has to parse a
        # model-facing string to say "12 files, 3 directories".
        return ToolResult(
            content=body,
            paths=[str(directory)],
            metadata={
                "entries": len(rows),
                "directories": sum(1 for row in rows if row.endswith("/")),
                "hidden": hidden,
            },
        )


def _size(path: Path) -> str:
    try:
        num = float(path.stat().st_size)
    except OSError:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.0f}{unit}" if unit == "B" else f"{num:.1f}{unit}"
        num /= 1024
    return "?"


register(ListDirTool())
