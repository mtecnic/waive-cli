"""Loop hygiene: notice repetition, tell the model, never take the decision.

A model that calls the same tool with the same arguments repeatedly is stuck, and left
alone it will burn the whole iteration budget doing it. Noticing is cheap; not noticing
costs the user a full context window.

**What this used to do was stop the turn and ask.** Three identical calls raised an
escalation, and declining it substituted an error result and ended the round. That is the
wrong instrument twice over: it blocks an autonomous run on a human answer, and the
detector cannot tell a loop from the commonest correct workflow -- edit, re-run the
check, edit, re-run the check -- where the command is identical *by necessity*. Both of
these were real, from one long session:

    patch -> tsc --noEmit -> ... -> write_file -> tsc --noEmit -> patch -> tsc
    patch -> vitest run   -> ... -> write_file -> vitest run   -> ...

So this now reports an *advisory*. It never vetoes a call, never rewrites one and never
asks the user anything: a legitimately repeated call is blocked by nothing and delayed by
nothing. The reminder escalates -- a short nudge first, then one naming the tool, the run
length and the arguments -- and the decision to change approach, gather more evidence or
finish stays with the model.

Also catches a variant a consecutive-identical check misses: alternating between two
calls (A, B, A, B, A, B) is just as stuck as repeating one.
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from dataclasses import dataclass, field

#: Run lengths that earn a reminder. The first is a short nudge; every later one repeats
#: the point in detail, because a model that ignored the short form needs the specifics.
DEFAULT_THRESHOLDS: tuple[int, ...] = (3, 5, 8)

#: Tools that are transparent to the chain: they neither count towards repetition nor
#: break it. Bookkeeping interleaved into a loop must not launder it -- `search_files X ->
#: todo -> search_files X` is still the same search twice, and a detector that let `todo`
#: reset the count would never fire on a model that narrates while it spins.
TRANSPARENT_TOOLS = frozenset({"todo"})

#: Cap on how much of the arguments a reminder quotes. Bounds the *reminder* only: the
#: chain always compares the full canonical string, so a looping `write_file` cannot
#: escape detection by being large, nor ride its whole payload into the next request.
PREVIEW_CHARS = 500


def call_signature(name: str, arguments: dict[str, object]) -> str:
    """Stable identity for a tool call. Key order must not matter."""
    try:
        payload = json.dumps(arguments, sort_keys=True, default=str)
    except (TypeError, ValueError):
        payload = repr(sorted(arguments.items()))
    return hashlib.sha256(f"{name}\x00{payload}".encode()).hexdigest()[:16]


def _preview(arguments: dict[str, object], limit: int = PREVIEW_CHARS) -> str:
    try:
        text = json.dumps(arguments, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = repr(sorted(arguments.items()))
    if len(text) <= limit:
        return text
    return f"{text[:limit]}… (+{len(text) - limit} more characters)"


@dataclass(slots=True)
class DoomReminder:
    """Advisory text for the model, and the facts behind it."""

    text: str
    tool_name: str = ""
    repeat_count: int = 0
    kind: str = ""


@dataclass(slots=True)
class DoomLoopDetector:
    """Tracks recent tool calls within a single turn."""

    thresholds: tuple[int, ...] = DEFAULT_THRESHOLDS
    window: int = 8
    transparent: frozenset[str] = TRANSPARENT_TOOLS
    preview_chars: int = PREVIEW_CHARS
    _recent: deque[tuple[str, str]] = field(default_factory=deque, init=False)
    #: Thresholds already announced, per signature, so one run does not re-announce the
    #: same count every round.
    _announced: dict[str, set[int]] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        ordered = sorted({int(t) for t in self.thresholds if int(t) >= 2})
        if not ordered:
            raise ValueError("doom thresholds must contain an integer >= 2")
        self.thresholds = tuple(ordered)

    @property
    def first_threshold(self) -> int:
        return self.thresholds[0]

    def progressed(self) -> None:
        """Something changed on disk, so the history before it proves nothing.

        A landed edit is the clearest evidence of progress ramp has, so it clears the
        window rather than merely discounting it.
        """
        self._recent.clear()
        self._announced.clear()

    def record(
        self, name: str, arguments: dict[str, object]
    ) -> DoomReminder | None:
        """Record a call and return advice for the model, or None.

        Failed and denied calls are recorded too. A model hammering a call that keeps
        being refused is exactly the run worth interrupting -- and it was the one case
        the old version skipped, because it only saw calls that succeeded.
        """
        if name in self.transparent:
            return None

        signature = call_signature(name, arguments)
        self._recent.append((name, signature))
        while len(self._recent) > self.window:
            self._recent.popleft()

        identical = sum(1 for _, sig in self._recent if sig == signature)
        reached = self._reached(signature, identical)
        if reached is not None:
            return self._identical_reminder(name, arguments, identical, reached)

        cycle = self._detect_cycle()
        if cycle is not None:
            reached = self._reached(f"cycle:{signature}", cycle)
            if reached is not None:
                return self._cycle_reminder(cycle, reached)
        return None

    def _reached(self, key: str, count: int) -> int | None:
        """The highest threshold this count has newly crossed, if any."""
        crossed = [t for t in self.thresholds if count >= t]
        if not crossed:
            return None
        highest = crossed[-1]
        seen = self._announced.setdefault(key, set())
        if highest in seen:
            return None
        seen.add(highest)
        return highest

    def _identical_reminder(
        self, name: str, arguments: dict[str, object], count: int, threshold: int
    ) -> DoomReminder:
        if threshold == self.first_threshold:
            text = (
                f"You have now called `{name}` {count} times with identical arguments. "
                "Re-read the last result before calling it again, then either change "
                "approach or say what you have concluded."
            )
        else:
            text = (
                f"`{name}` has now been called {count} times with identical arguments:\n"
                f"    {_preview(arguments, self.preview_chars)}\n"
                "Repeating it will return the same thing again. Change the arguments, "
                "try a different tool, or stop and report what you found."
            )
        return DoomReminder(
            text=text, tool_name=name, repeat_count=count, kind="identical"
        )

    def _cycle_reminder(self, count: int, threshold: int) -> DoomReminder:
        detail = (
            "" if threshold == self.first_threshold
            else " Alternating between them makes no more progress than repeating one."
        )
        return DoomReminder(
            text=(
                f"The same small set of tool calls has repeated {count} times without "
                f"anything changing.{detail} Re-read what they returned and take a "
                "different approach, or conclude."
            ),
            repeat_count=count,
            kind="cycle",
        )

    def _detect_cycle(self) -> int | None:
        """Detect a repeating A,B,A,B pattern of length 2 or 3.

        Requires the whole window to be built from one repeating block, so genuinely
        alternating-but-progressing work (read, patch, read, patch on *different*
        files) does not trip it -- those have different signatures.
        """
        signatures = [sig for _, sig in self._recent]
        for size in (2, 3):
            needed = size * self.first_threshold
            if len(signatures) < needed:
                continue
            tail = signatures[-needed:]
            block = tail[:size]
            if len(set(block)) == size and all(
                tail[index] == block[index % size] for index in range(needed)
            ):
                return self.first_threshold
        return None
