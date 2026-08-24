"""Persistent memory across sessions (ARCH.md §5).

Facts the agent should carry between conversations: how the user likes things done,
project constraints that are not derivable from the code. Stored as plain markdown so
a human can read and edit it directly.

Budgeted by characters and injected into every turn, so entries must be compact and
high-signal. Task progress and temporary state do not belong here -- they belong in
the session transcript.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ramp.util.fs import atomic_write_bytes

DEFAULT_BUDGET = 4000


@dataclass(slots=True)
class MemoryStore:
    """Markdown-backed memory, one file per scope."""

    directory: Path
    budget: int = DEFAULT_BUDGET

    def path_for(self, scope: str) -> Path:
        return self.directory / f"{scope}.md"

    def read(self, scope: str) -> str:
        path = self.path_for(scope)
        if not path.is_file():
            return ""
        try:
            return path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""

    def write(self, scope: str, content: str) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        # Atomic: a torn write here is not a recoverable cache but the user's own memory,
        # and a half-written file is lost permanently.
        atomic_write_bytes(
            self.path_for(scope), (content.strip() + "\n").encode("utf-8")
        )

    def append(self, scope: str, entry: str) -> None:
        existing = self.read(scope)
        entry = entry.strip()
        if not entry:
            return
        if entry in existing:
            return  # already recorded; do not duplicate
        combined = f"{existing}\n- {entry}" if existing else f"- {entry}"
        self.write(scope, combined)

    def remove(self, scope: str, needle: str) -> bool:
        existing = self.read(scope)
        if needle not in existing:
            return False
        kept = [line for line in existing.splitlines() if needle not in line]
        self.write(scope, "\n".join(kept))
        return True

    def scopes(self) -> list[str]:
        if not self.directory.is_dir():
            return []
        return sorted(p.stem for p in self.directory.glob("*.md"))

    def render(self) -> str:
        """All memory, trimmed to the character budget.

        Trimming keeps the *oldest* entries: memory is curated deliberately, so an
        entry near the top was recorded first and is usually the more foundational one.
        """
        blocks = []
        for scope in self.scopes():
            content = self.read(scope)
            if content:
                blocks.append(f"[{scope}]\n{content}")

        rendered = "\n\n".join(blocks)
        if len(rendered) <= self.budget:
            return rendered
        return rendered[: self.budget] + "\n[memory truncated to fit the budget]"
