"""What the model is doing right now, in two words.

The reasoning stream used to be shown as a sliding 110-character window over the raw
tokens. It cannot be read: reasoning arrives at a median of 76 chars/sec and a p90 of
414, against a comfortable reading speed of about 4-5 words/sec. The whole line was
being replaced every 1.4 seconds typically, and every 0.27 seconds at p90. Any design
that shows all of the text fails; the only question is what to throw away.

So this throws away almost all of it and keeps the moments. Measured over 800 traces and
20,671 sentences from the archive, **14% of sentences declare an intent** -- "Let me
check…", "Wait —", "I'll implement…" -- and the rest is elaboration between them. At
median stream rate that is a label change roughly every five seconds, which is a pace a
person can actually read.

**Match stated intent, never topic.** That rule came out of the data rather than taste.
Intent rules -- a first-person verb of intent, or a self-correction opener -- were right
4 times out of 4 on hand-checked samples. Topic rules were right 2 out of 4: a
"weighing options" rule fired on "Either way, I set it to 150" (that is concluding) and
on a stray "rather than"; a "checking the spec" rule fired on "easier for me to write the
doc". Both are gone. A label that is wrong is worse than no label, because the whole
point is to tell you something true about a process you cannot otherwise see.

`classify` returning ``None`` is the ordinary case, not a failure.
"""

from __future__ import annotations

import re
from enum import StrEnum


class Phase(StrEnum):
    RECONSIDERING = "reconsidering"
    VERIFYING = "verifying"
    READING = "reading"
    DRAFTING = "drafting"
    DELIBERATING = "deliberating"
    RECALLING = "recalling"
    CONCLUDING = "concluding"


# Lowercase, present participle, trailing ellipsis -- the house style set by
# `lane.CHARMS`. `deliberating` deliberately borrows PLAN's "thinking it through…"
# because it means the same thing there; nothing else overlaps, so the two tables can
# never contradict each other on screen.
PHRASES: dict[Phase, str] = {
    Phase.RECONSIDERING: "reconsidering…",
    Phase.VERIFYING: "verifying…",
    Phase.READING: "reading…",
    Phase.DRAFTING: "drafting the change…",
    Phase.DELIBERATING: "thinking it through…",
    Phase.RECALLING: "re-reading the task…",
    Phase.CONCLUDING: "settling on an answer…",
}

# What it says before any intent has been declared, and again once a phase has gone
# stale. Not "thinking…", which said nothing; this at least distinguishes "working" from
# "waiting on the network".
NEUTRAL = "analyzing…"

# How long a phase stands after the sentence that set it. Longer than the ~5s median gap
# between intent sentences, so it holds through active reasoning and only lapses when the
# model has genuinely moved on to something the rules cannot name.
HOLD_SECONDS = 8.0

# A first-person declaration of intent. Everything downstream keys off this rather than
# off subject matter.
_INTENT = (
    # The leading \b is load-bearing: without it `i'?ll` matches the "ill" inside
    # "w[ill] make", and "This will make it easier for me to write the doc" was
    # confidently labelled `drafting`.
    r"\b(?:let me|let's|i'?ll|i will|i should|i need to|i'?m going to)\s+"
    r"(?:just\s+|quickly\s+|also\s+|first\s+|now\s+|actually\s+)?(?:re-?)?"
)

# Ordered; first match wins. `reconsidering` leads because its opener is the most
# distinctive thing in the corpus and the most interesting thing to surface -- a model
# visibly changing its mind.
RULES: tuple[tuple[Phase, re.Pattern[str]], ...] = tuple(
    (phase, re.compile(pattern, re.IGNORECASE))
    for phase, pattern in (
        (
            Phase.RECONSIDERING,
            r"^\s*(?:wait\b|no[,—-]|no wait|hmm\b|actually\b|hold on\b|but wait\b"
            r"|scratch that\b|on reflection\b)",
        ),
        (
            Phase.VERIFYING,
            _INTENT + r"(?:check|verify|confirm|test|run|count|recount|make sure|prove)\b",
        ),
        (
            Phase.READING,
            _INTENT + r"(?:read|look|open|find|search|grep|see|inspect|trace|grab|review)\b",
        ),
        (
            Phase.DRAFTING,
            _INTENT
            + r"(?:write|add|create|implement|fix|update|make|define|build|draft|refactor)\b",
        ),
        (
            Phase.DELIBERATING,
            _INTENT + r"(?:think|reconsider|reason|work through|figure)\b",
        ),
        (
            Phase.RECALLING,
            r"\b(?:the user|they)\s+(?:said|asked|wants?|explicitly|mentioned)\b",
        ),
        (
            Phase.CONCLUDING,
            r"\b(?:so the (?:answer|fix|issue|problem) is|that means|therefore|in short)\b",
        ),
    )
)

# Below this a fragment is punctuation or a stray token, not a thought.
MIN_SENTENCE = 12
# A sentence that never ends. Reasoning runs on without terminal punctuation often
# enough to matter, and this cap is also what keeps the cost per delta fixed rather than
# growing with the length of the turn.
MAX_BUFFER = 400

_COMPLETED = re.compile(r"[^.!?\n]*[.!?\n]+")


def classify(sentence: str) -> Phase | None:
    """The phase a sentence declares, or ``None`` -- which is the common answer."""
    if len(sentence) < MIN_SENTENCE:
        return None
    for phase, pattern in RULES:
        if pattern.search(sentence):
            return phase
    return None


class PhaseTracker:
    """Turns a stream of reasoning deltas into a phase that changes at reading pace.

    Fed raw deltas; buffers to sentence boundaries; classifies each completed sentence.
    The buffer is bounded, so the work done per delta does not grow with the turn -- the
    display this replaces re-split the entire accumulated reasoning on every token, which
    on a 74,000-character trace meant the last tokens each re-split 74KB on the UI thread.
    """

    __slots__ = ("_buffer", "_phase", "_since", "_thoughts")

    def __init__(self) -> None:
        self._buffer = ""
        self._phase: Phase | None = None
        self._since = 0.0
        self._thoughts = 0

    @property
    def phase(self) -> Phase | None:
        return self._phase

    @property
    def thoughts(self) -> int:
        """Completed reasoning sentences seen this turn."""
        return self._thoughts

    def feed(self, text: str, now: float) -> None:
        """Take a delta. ``now`` is passed in so the caller owns the clock."""
        if not text:
            return
        self._buffer += text

        while (match := _COMPLETED.match(self._buffer)) is not None:
            self._consume(match.group(0), now)
            self._buffer = self._buffer[match.end() :]

        if len(self._buffer) > MAX_BUFFER:
            self._consume(self._buffer, now)
            self._buffer = ""

    def label(self, now: float) -> str:
        """The phrase to show. Falls back once the current phase has gone stale."""
        if self._phase is None or now - self._since > HOLD_SECONDS:
            return NEUTRAL
        return PHRASES[self._phase]

    def _consume(self, sentence: str, now: float) -> None:
        cleaned = " ".join(sentence.split())
        if len(cleaned) < MIN_SENTENCE:
            return
        self._thoughts += 1
        if (phase := classify(cleaned)) is not None:
            self._phase = phase
            self._since = now
