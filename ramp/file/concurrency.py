"""Optimistic concurrency for file edits (ARCH.md §6).

The agent reads a file, reasons about it, then edits it. If the file changed in
between -- the user saved in their editor, a formatter ran, a build wrote to it -- the
edit is being applied to content the model never saw.

``FileStateCache`` records what was read so the edit can detect that. Crucially there
is exactly **one** instance per session, injected through ``ToolContext``. The previous
implementation of this project instantiated it as a module-level global inside each
tool file, so ``read_file`` recorded into one instance and ``patch`` checked a
different, always-empty one -- and since an absent snapshot means "no basis to object",
the check never once fired.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from ramp.error.types import StaleContentError


@dataclass(frozen=True, slots=True)
class FileSnapshot:
    size: int
    digest: str

    @classmethod
    def of(cls, raw: bytes) -> FileSnapshot:
        return cls(size=len(raw), digest=hashlib.sha256(raw).hexdigest())


class FileStateCache:
    """Remembers the content the agent has actually seen, per file."""

    def __init__(self) -> None:
        self._snapshots: dict[Path, FileSnapshot] = {}
        #: 1-based inclusive line ranges the agent has actually been SHOWN, per file.
        #: `record` used to imply "saw the whole file" even for an 80-of-742-line
        #: ranged read, so `patch`'s read-gate passed on content never rendered --
        #: 3 of 9 real not-found errors were edits against unseen text.
        self._seen_ranges: dict[Path, list[tuple[int, int]]] = {}

    def record(
        self, path: Path, raw: bytes, *, shown: tuple[int, int] | None = None
    ) -> FileSnapshot:
        """Record content the agent saw. ``shown`` narrows it to a line range;
        None means the whole file was rendered."""
        snapshot = FileSnapshot.of(raw)
        key = Path(path)
        fresh = key not in self._snapshots or self._snapshots[key].digest != snapshot.digest
        self._snapshots[key] = snapshot
        if fresh:
            self._seen_ranges[key] = []
        if shown is None:
            total = raw.count(b"\n") + 1
            self._seen_ranges[key] = [(1, max(1, total))]
        else:
            self._seen_ranges.setdefault(key, []).append(shown)
        return snapshot

    def has_seen_lines(self, path: Path, first: int, last: int) -> bool:
        """Whether every line in [first, last] was rendered to the agent."""
        ranges = self._seen_ranges.get(Path(path), [])
        needed = set(range(first, last + 1))
        for lo, hi in ranges:
            needed -= set(range(lo, hi + 1))
            if not needed:
                return True
        return not needed

    def get(self, path: Path) -> FileSnapshot | None:
        return self._snapshots.get(Path(path))

    def forget(self, path: Path) -> None:
        self._snapshots.pop(Path(path), None)
        self._seen_ranges.pop(Path(path), None)

    def clear(self) -> None:
        self._snapshots.clear()
        self._seen_ranges.clear()

    def has_seen(self, path: Path) -> bool:
        return Path(path) in self._snapshots

    def assert_current(self, path: Path, raw: bytes) -> None:
        """Raise if ``raw`` differs from what was recorded for ``path``.

        A file with no snapshot passes: the agent may legitimately write a file it
        never read. Enforcing "must read before write" is the edit tool's job, not
        this one's, because the two failures need different messages.
        """
        recorded = self._snapshots.get(Path(path))
        if recorded is None:
            return

        current = FileSnapshot.of(raw)
        if current.digest != recorded.digest:
            raise StaleContentError(
                str(path),
                "it was modified after Waive last read it. Read it again before editing, "
                "so the edit applies to the current content.",
            )
