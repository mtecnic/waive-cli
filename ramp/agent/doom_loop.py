"""Doom-loop detection (ARCH.md §3).

A model that calls the same tool with the same arguments repeatedly is stuck, and left
alone it will burn the whole iteration budget doing it. Detecting the repetition and
escalating is cheap; not detecting it costs the user a full context window.

Also catches a subtler variant the simple version misses: alternating between two
calls (A, B, A, B, A, B) is just as stuck as repeating one, and a naive
consecutive-identical check never fires on it.
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from dataclasses import dataclass, field


def call_signature(name: str, arguments: dict[str, object]) -> str:
    """Stable identity for a tool call. Key order must not matter."""
    try:
        payload = json.dumps(arguments, sort_keys=True, default=str)
    except (TypeError, ValueError):
        payload = repr(sorted(arguments.items()))
    return hashlib.sha256(f"{name}\x00{payload}".encode()).hexdigest()[:16]


@dataclass(slots=True)
class DoomVerdict:
    is_stuck: bool
    tool_name: str = ""
    repeat_count: int = 0
    kind: str = ""

    def describe(self) -> str:
        if self.kind == "cycle":
            return (
                f"the same small set of tool calls has repeated {self.repeat_count} times "
                "without progress"
            )
        return f"{self.tool_name} has been called {self.repeat_count} times with identical arguments"


@dataclass(slots=True)
class DoomLoopDetector:
    """Tracks recent tool calls within a single turn."""

    threshold: int = 3
    window: int = 8
    _recent: deque[tuple[str, str]] = field(default_factory=deque, init=False)

    def progressed(self) -> None:
        """Something changed on disk, so the history before it proves nothing.

        The detector compares `(name, arguments)` and nothing else, which makes the
        commonest correct workflow look exactly like a loop: edit, re-run the check,
        edit, re-run the check. The command is identical *by necessity* -- that is what
        "run the tests again" means -- but the world moved between the calls. Two real
        false positives from one long session:

            patch -> tsc --noEmit -> ... -> write_file -> tsc --noEmit -> patch -> tsc
            patch -> vitest run   -> ... -> write_file -> vitest run   -> ...

        Both were the agent working correctly, and both would have interrupted the user
        to ask whether to carry on. A landed edit is the clearest evidence of progress
        ramp has, so it clears the window rather than merely discounting it.
        """
        self._recent.clear()

    def record(self, name: str, arguments: dict[str, object]) -> DoomVerdict:
        """Record a call and report whether the agent appears stuck."""
        signature = call_signature(name, arguments)
        self._recent.append((name, signature))
        while len(self._recent) > self.window:
            self._recent.popleft()

        identical = sum(1 for _, sig in self._recent if sig == signature)
        if identical >= self.threshold:
            return DoomVerdict(
                is_stuck=True, tool_name=name, repeat_count=identical, kind="identical"
            )

        cycle = self._detect_cycle()
        if cycle is not None:
            return DoomVerdict(
                is_stuck=True, tool_name=name, repeat_count=cycle, kind="cycle"
            )

        return DoomVerdict(is_stuck=False)

    def _detect_cycle(self) -> int | None:
        """Detect a repeating A,B,A,B pattern of length 2 or 3.

        Requires the whole window to be built from one repeating block, so genuinely
        alternating-but-progressing work (read, patch, read, patch on *different*
        files) does not trip it -- those have different signatures.
        """
        signatures = [sig for _, sig in self._recent]
        for size in (2, 3):
            needed = size * self.threshold
            if len(signatures) < needed:
                continue
            tail = signatures[-needed:]
            block = tail[:size]
            if len(set(block)) == size and all(
                tail[index] == block[index % size] for index in range(needed)
            ):
                return self.threshold
        return None
