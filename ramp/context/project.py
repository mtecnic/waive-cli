"""Project instruction files (ARCH.md §5).

Picks up the conventions files a repository already carries, so ramp respects a
project's rules without the user restating them. Reads the same files other agents
use, on the principle that a repo should not need one instruction file per tool.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

# Checked in order; all that exist are included.
PROJECT_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    "RAMP.md",
    ".cursorrules",
    ".github/copilot-instructions.md",
)

MAX_FILE_CHARS = 12_000


@dataclass(slots=True)
class ProjectInstructions:
    files: dict[str, str]

    @property
    def is_empty(self) -> bool:
        return not self.files

    def render(self) -> str:
        blocks = []
        for name, content in self.files.items():
            blocks.append(f"--- {name} ---\n{content.strip()}")
        return "\n\n".join(blocks)


def load(root: Path) -> ProjectInstructions:
    """Read project instruction files from ``root``, nearest first."""
    found: dict[str, str] = {}

    for name in PROJECT_FILES:
        path = root / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not text.strip():
            continue
        if len(text) > MAX_FILE_CHARS:
            text = text[:MAX_FILE_CHARS] + "\n[... truncated ...]"
        found[name] = text

    return ProjectInstructions(files=found)
