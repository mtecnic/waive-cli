"""Overflow storage for large tool results (from OpenCode; absent from ARCH.md).

Truncating a 5,000-line test failure to fit the context throws away the part the agent
needs, and it cannot ask for the rest. Writing the whole thing to a file and returning
a summary plus a path means nothing is lost -- the agent reads the range it wants with
`read_file`.

Files live under the profile's cache and are pruned by age, so this cannot grow without
bound on a long-running install.

The design comes from opencode (github.com/anomalyco/opencode, MIT).
"""

from __future__ import annotations

import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from ramp.util.log import get_logger

log = get_logger(__name__)

# Results larger than this are spilled to disk instead of truncated.
SPILL_THRESHOLD = 32_000
# How much of the content still goes inline alongside the path. Head-and-tail is the
# right sample for a log and the wrong one for source, where the middle is the code --
# so these are generous enough that spilling stays rare rather than routine. Source has
# its own answer now: an oversized default `read_file` of a .py renders a skeleton
# (`ramp/file/skeleton.py`) instead of ever reaching a spill, since the "full output"
# of a source file already exists on disk at its own path.
INLINE_HEAD = 6000
INLINE_TAIL = 2000
MAX_AGE_SECONDS = 7 * 86400


@dataclass(slots=True)
class StoredOutput:
    path: Path
    total_chars: int
    total_lines: int

    def summary(self, head: str, tail: str) -> str:
        """What the model sees: both ends, plus where to find the middle."""
        return (
            f"{head}\n"
            f"\n[... {self.total_chars - len(head) - len(tail):,} characters omitted ...]\n\n"
            f"{tail}\n"
            f"\n[Full output ({self.total_lines:,} lines, {self.total_chars:,} chars) saved to "
            f"{self.path}\n"
            f" Read any part of it with read_file, e.g. "
            f"read_file(path='{self.path}', offset=200, limit=100)]"
        )


class OutputStore:
    """Spills oversized tool output to disk."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def should_spill(self, content: str, limit: int = SPILL_THRESHOLD) -> bool:
        return len(content) > limit

    def store(self, content: str, *, tool: str = "output") -> StoredOutput | None:
        """Write ``content`` to disk. Returns None if it could not be written."""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / f"{tool}-{uuid.uuid4().hex[:8]}.txt"
            path.write_text(content, encoding="utf-8")
        except OSError as exc:
            # Falling back to truncation is worse but survivable; never fail the tool.
            log.warning("could not spill tool output to disk: %s", exc)
            return None

        return StoredOutput(
            path=path, total_chars=len(content), total_lines=content.count("\n") + 1
        )

    def spill(self, content: str, *, tool: str = "output") -> str:
        """Store ``content`` and return the text the model should see."""
        stored = self.store(content, tool=tool)
        if stored is None:
            return content[:SPILL_THRESHOLD] + "\n[output truncated; could not save to disk]"

        head = content[:INLINE_HEAD]
        tail = content[-INLINE_TAIL:]
        return stored.summary(head, tail)

    def prune(self, max_age: float = MAX_AGE_SECONDS) -> int:
        """Delete stored output older than ``max_age``. Returns how many went."""
        return prune_directory(self.directory, "*.txt", max_age)


def prune_scratch(root: Path, max_age: float = MAX_AGE_SECONDS) -> int:
    """Delete session scratch directories nothing has touched for ``max_age``.

    A whole directory per session, judged by its newest file: a session that wrote a
    note yesterday keeps everything it wrote last month. Returns how many went.
    """
    if not root.is_dir():
        return 0
    cutoff = time.time() - max_age
    removed = 0
    for session_dir in root.iterdir():
        if not session_dir.is_dir():
            continue
        try:
            newest = max(
                (p.stat().st_mtime for p in session_dir.rglob("*")),
                default=session_dir.stat().st_mtime,
            )
            if newest < cutoff:
                shutil.rmtree(session_dir)
                removed += 1
        except OSError:
            continue
    return removed


def prune_directory(
    directory: Path, pattern: str = "*", max_age: float = MAX_AGE_SECONDS
) -> int:
    """Delete files under ``directory`` older than ``max_age``. Returns how many went.

    Shared with the browser's screenshot directory, which had no pruning at all -- the
    only thing bounding its growth was a filename collision that made every capture of
    one URL overwrite the last, and that collision was a bug worth removing.
    """
    if not directory.is_dir():
        return 0
    cutoff = time.time() - max_age
    removed = 0
    for path in directory.glob(pattern):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed
