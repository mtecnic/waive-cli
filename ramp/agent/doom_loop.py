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

**Outcomes are tracked separately from actions, and survive `progressed()`.** The action
window answers "same request N times in a row"; the miss it shipped with was 8 identical
failing `browser goto` calls interleaved with edits -- every landed edit cleared the
window, so no run of 8 ever held 3. The outcome counter is the complement: same call,
byte-identical result, counted across the whole turn. Survival through `progressed()` is
the point, not an oversight -- a landed edit invalidates the action history, but the same
probe returning the same bytes *after* the edit is precisely the "same failure, still not
fixed" evidence. A changed outcome resets the run, because for a probe that change is the
true progress signal.
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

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

#: Distinct fetches of ONE resource in one turn before it is worth a word. High on
#: purpose -- see `record_resource`.
RESOURCE_FETCH_LIMIT = 8

#: Consecutive failing results -- any tool, any error -- before it is worth a word.
#: Every counter above keys on a call signature, and the two runs that actually ended
#: sessions had no two signatures alike: five plan-mode refusals of five *different*
#: commands, and twelve `exit_plan` refusals each carrying a slightly different plan.
#: Nothing fired for either. Higher than the repeat ladder because two or three errors
#: in a row is ordinary exploration; five without a single success is a wall.
CONSECUTIVE_ERROR_THRESHOLDS: tuple[int, ...] = (5, 9)


def call_signature(name: str, arguments: dict[str, object]) -> str:
    """Stable identity for a tool call. Key order must not matter."""
    try:
        payload = json.dumps(arguments, sort_keys=True, default=str)
    except (TypeError, ValueError):
        payload = repr(sorted(arguments.items()))
    return hashlib.sha256(f"{name}\x00{payload}".encode()).hexdigest()[:16]


def outcome_signature(name: str, content: str) -> str:
    """Stable identity for what a call *returned*.

    First 2000 characters, deliberately: a spilled result's head is a pure sample of the
    output (INLINE_HEAD is larger), so two identical big outputs still hash identically,
    while the per-spill path in the trailing summary never reaches the hash. No digit or
    timestamp normalisation -- error text repeats byte-identically in practice, and
    speculative normalisation would be guessing; add it only if live runs show near-misses.
    """
    return hashlib.sha256(f"{name}\x00{content.strip()[:2000]}".encode()).hexdigest()[:16]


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
    #: Per-action outcome runs: action signature -> (last outcome signature, consecutive
    #: occurrences of that pairing). "Consecutive" counts occurrences of *that action*,
    #: so interleaving other tools cannot break a run. Never cleared by `progressed()`.
    _outcome_runs: dict[str, tuple[str, int]] = field(default_factory=dict, init=False)
    #: Announced thresholds for outcome runs. Separate from `_announced` because
    #: `progressed()` clears that one and must not touch this.
    _outcome_announced: dict[str, set[int]] = field(default_factory=dict, init=False)
    #: Per-turn fetch counts by RESOURCE (absolute path etc.), not by arguments.
    #: The exact-argument fingerprint is blind to chunk-walking: one real session
    #: read `src/main.ts` 24 times with 24 different ranges -- and the same file 26
    #: more times split across an absolute and a relative spelling. Survives
    #: `progressed()` for the same reason the outcome runs do.
    _resource_fetches: dict[str, int] = field(default_factory=dict, init=False)
    _resource_announced: set[str] = field(default_factory=set, init=False)
    #: A run keyed on the OUTCOME alone: the same error text from calls whose arguments
    #: differ every time. `exit_plan` was refused twelve times with `title: Field
    #: required` while the plan body changed on every attempt, so the action-keyed run
    #: above never reached two.
    _same_outcome: tuple[str, int] = field(default=("", 0), init=False)
    _same_outcome_announced: set[int] = field(default_factory=set, init=False)
    #: The distinct calls that produced the current run of one error. When there is only
    #: one, the action-keyed counter above is already saying it, and a second advisory
    #: for the same event is noise.
    _same_outcome_actions: set[str] = field(default_factory=set, init=False)
    #: Consecutive failing results, whatever the tool and whatever the error. Reset by
    #: any success -- that, not a landed edit, is what proves the wall was got past.
    _error_run: int = field(default=0, init=False)
    _error_announced: set[int] = field(default_factory=set, init=False)
    #: The distinct calls in the current run of failures. One call failing over and over
    #: is the action-keyed counter's case; this one exists for the run where nothing
    #: repeats and only the failing does.
    _error_actions: set[str] = field(default_factory=set, init=False)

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
        window rather than merely discounting it. The outcome runs deliberately
        survive: the edit invalidates the *action* history, and whether it changed
        anything the probes observe is exactly what the outcome counter measures.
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

    def record_outcome(
        self,
        name: str,
        arguments: dict[str, object],
        content: str,
        *,
        is_error: bool,
    ) -> DoomReminder | None:
        """Record what a call returned; advise when the same call keeps returning it.

        Keyed by the full call signature -- the *call* must be identical, so
        `read_file a.py` and `read_file b.py` both returning `[file is empty]` never
        pair up. Errors escalate on the full ladder; identical successes only from the
        second threshold, because a repeated identical error is the signal while a
        repeated identical success (`git status`, clean, twice) is much weaker evidence.
        """
        if name in self.transparent:
            return None

        action = call_signature(name, arguments)
        outcome = outcome_signature(name, content)
        last, count = self._outcome_runs.get(action, ("", 0))
        count = count + 1 if outcome == last else 1
        self._outcome_runs[action] = (outcome, count)
        self._track_failure(action, outcome, is_error=is_error)

        # Every counter is updated before any is consulted: an advisory that returned
        # early would leave the others blind to the call that triggered it.
        return (
            self._outcome_advice(name, count, action, is_error=is_error)
            or self._same_outcome_advice(name, is_error=is_error)
            or self._consecutive_error_advice()
        )

    def _track_failure(self, action: str, outcome: str, *, is_error: bool) -> None:
        """Advance, or clear, the two counters that do not key on the call.

        A success clears both: whatever the model was hitting, it got past it. A landed
        edit does not, which is why `progressed()` leaves them alone -- the same refusal
        arriving after an edit is the evidence, not the noise.
        """
        if not is_error:
            self._error_run = 0
            self._error_announced.clear()
            self._error_actions.clear()
            self._same_outcome = ("", 0)
            self._same_outcome_announced.clear()
            self._same_outcome_actions.clear()
            return
        self._error_run += 1
        self._error_actions.add(action)
        seen, run = self._same_outcome
        if outcome != seen:
            self._same_outcome_announced.clear()
            self._same_outcome_actions.clear()
        self._same_outcome = (outcome, run + 1 if outcome == seen else 1)
        self._same_outcome_actions.add(action)

    def _outcome_advice(
        self, name: str, count: int, action: str, *, is_error: bool
    ) -> DoomReminder | None:
        ladder = self.thresholds if is_error else self.thresholds[1:]
        crossed = [t for t in ladder if count >= t]
        if not crossed:
            return None
        highest = crossed[-1]
        seen = self._outcome_announced.setdefault(f"outcome:{action}", set())
        if highest in seen:
            return None
        seen.add(highest)

        if is_error:
            text = (
                f"`{name}` has now failed {count} times with the same error, including "
                "after your intervening changes -- whatever you changed is not reaching "
                "it. Read the error text again before calling it once more."
            )
        else:
            text = (
                f"`{name}` has returned byte-identical output {count} times, including "
                "after your edits. The thing you are changing is not affecting what "
                "this call observes."
            )
        return DoomReminder(text=text, tool_name=name, repeat_count=count, kind="outcome")

    def _same_outcome_advice(self, name: str, *, is_error: bool) -> DoomReminder | None:
        """The same error, from calls that were never twice the same.

        The live run: a finished plan re-sent twelve times against `title: Field
        required`, every attempt a few characters different, so nothing that hashes the
        arguments ever saw a repeat. What repeated was the answer.
        """
        if not is_error or len(self._same_outcome_actions) < 2:
            # One call repeating one error is the action-keyed counter's job; saying it
            # twice would double every reminder that counter already produces.
            return None
        _, count = self._same_outcome
        crossed = [t for t in self.thresholds if count >= t]
        if not crossed or crossed[-1] in self._same_outcome_announced:
            return None
        self._same_outcome_announced.add(crossed[-1])
        return DoomReminder(
            text=(
                f"The last {count} tool calls all failed with the same error, even "
                "though you changed the arguments each time. The arguments are not what "
                "it is objecting to -- read the error text and change what it names, or "
                "do something else."
            ),
            tool_name=name,
            repeat_count=count,
            kind="same_error",
        )

    def _consecutive_error_advice(self) -> DoomReminder | None:
        """A run of failures with nothing succeeding in between.

        The complement to every signature-keyed counter here: five plan-mode refusals of
        five *different* commands tripped none of them, and the session ended with no
        answer. What the run has in common is only that none of it worked.
        """
        if len(self._error_actions) < 2:
            return None  # one call failing repeatedly is already covered, twice over
        crossed = [t for t in CONSECUTIVE_ERROR_THRESHOLDS if self._error_run >= t]
        if not crossed or crossed[-1] in self._error_announced:
            return None
        self._error_announced.add(crossed[-1])
        return DoomReminder(
            text=(
                f"{self._error_run} tool calls in a row have failed, with nothing "
                "succeeding in between. Whatever you are trying to do this way is being "
                "refused or is broken: read the last few errors together, and if they "
                "name a limit rather than a mistake, say so and work within it."
            ),
            repeat_count=self._error_run,
            kind="consecutive_errors",
        )

    def record_resource(self, name: str, resource: str | None) -> DoomReminder | None:
        """Count fetches per resource, regardless of arguments.

        Advises once, at a deliberately high threshold: read-heavy workflows are
        legitimate, and eight visits to one file in one turn is where "thorough"
        reliably turned into "circling" in the mined sessions.
        """
        if name in self.transparent or not resource:
            return None
        key = str(Path(resource).resolve()) if not resource.startswith(("http", "role=")) else resource
        count = self._resource_fetches.get(key, 0) + 1
        self._resource_fetches[key] = count
        if count < RESOURCE_FETCH_LIMIT or key in self._resource_announced:
            return None
        self._resource_announced.add(key)
        return DoomReminder(
            text=(
                f"You have now fetched {resource} {count} times this turn (different "
                "ranges or spellings included). If you still need its contents, read "
                "it once without a range and work from that."
            ),
            tool_name=name,
            repeat_count=count,
            kind="resource",
        )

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
