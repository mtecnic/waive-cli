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

import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from ramp.file.skeleton import MAX_LINE_CHARS, clip_line
from ramp.util.log import get_logger
from ramp.util.text import cut_middle

log = get_logger(__name__)

# Default ceiling when a caller does not pass one. The live path must pass
# `context.max_result_chars` (`tool.max_result_chars`); skill and web_fetch used
# to call should_spill() with this default and ignore the config key.
SPILL_THRESHOLD = 32_000
# How much of the content still goes inline alongside the path, in whole lines from
# each end. Head-and-tail is the right sample for a log and the wrong one for source,
# where the middle is the code -- so these are generous enough that spilling stays rare
# rather than routine. Source has its own answer now: an oversized default `read_file`
# of a .py renders a skeleton (`ramp/file/skeleton.py`) instead of ever reaching a
# spill, since the "full output" of a source file already exists on disk at its own path.
INLINE_HEAD = 6000
INLINE_TAIL = 2000
MAX_AGE_SECONDS = 7 * 86400
_UNSAVED = "\n[output truncated; could not save to disk]"
#: A line a tool already clipped ends in `clip_line`'s marker, a line number's width
#: past `MAX_LINE_CHARS` at most. Clipped again, the marker named the clipped length.
_CLIPPED = re.compile(r"… \[line truncated, \d+ chars\]\Z")
_CLIPPED_SLACK = 64


@dataclass(slots=True)
class StoredOutput:
    path: Path
    total_chars: int
    total_lines: int

    def summary(self, sample: str) -> str:
        """What the model sees: the sample, plus where to find the rest."""
        return (
            f"{sample}\n"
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
            path=path, total_chars=len(content), total_lines=len(_lines(content))
        )

    def spill(self, content: str, *, tool: str = "output", limit: int = SPILL_THRESHOLD) -> str:
        """Store ``content`` and return the text the model should see.

        When it cannot be stored, ``content`` is cut to ``limit`` instead, head and tail
        both. It was the first 32,000 characters, whatever the limit: `terminal` hands
        over its whole capture when a store exists, so on a full disk a failing test
        run lost its summary and came back sixteen times over a 2,000 budget.
        """
        stored = self.store(content, tool=tool)
        if stored is None:
            return cut_middle(content, limit - len(_UNSAVED)) + _UNSAVED
        return stored.summary(_sample(content))

    def prune(self, max_age: float = MAX_AGE_SECONDS) -> int:
        """Delete stored output older than ``max_age``. Returns how many went."""
        return prune_directory(self.directory, "*.txt", max_age)


def _lines(content: str) -> list[str]:
    """``content`` split the way `read_file` numbers the file it is stored in: `\\r\\n`
    and a lone `\\r` end a line as `\\n` does, and a final newline adds no line. So a
    range named in the preview is one a read can take."""
    text = content.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "" and text.endswith("\n"):
        lines.pop()
    return lines


def _sample(content: str) -> str:
    """Whole lines from both ends of ``content``, each clipped as `read_file` clips a
    line, and the range of lines between them.

    Cut by characters, the sample was 6,000 from the front and 2,000 from the back --
    of one 633,007-character line, when a search matched a minified bundle. Built from
    the clipped lines and counted in lines, a clip marker is never also counted as
    omitted text. Each end keeps at least one line, so the last thing printed -- a
    test run's summary -- is always shown.
    """
    view = [_preview_line(line) for line in _lines(content)]
    head = used = 0
    while head < len(view) and (head == 0 or used + len(view[head]) + 1 <= INLINE_HEAD):
        used += len(view[head]) + 1
        head += 1
    tail = used = 0
    while head + tail < len(view) and (
        tail == 0 or used + len(view[-1 - tail]) + 1 <= INLINE_TAIL
    ):
        used += len(view[-1 - tail]) + 1
        tail += 1
    if head + tail == len(view):
        return "\n".join(view)
    # "Of the saved output": the lines shown may carry numbers of their own -- a spilled
    # `read_file` window starts at 5,001 -- and the range is the spill file's.
    return (
        "\n".join(view[:head])
        + f"\n\n[... lines {head + 1}-{len(view) - tail} of the saved output omitted ...]\n\n"
        + "\n".join(view[len(view) - tail :])
    )


def _preview_line(line: str) -> str:
    """``line`` clipped for the preview, unless a tool already clipped it: then its
    marker gives the real length, and clipping it again would replace that with the
    clipped one -- `[line truncated, 2038 chars]` for a line of 50,007."""
    if MAX_LINE_CHARS < len(line) <= MAX_LINE_CHARS + _CLIPPED_SLACK and _CLIPPED.search(line):
        return line
    return clip_line(line)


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
