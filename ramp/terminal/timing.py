"""How long a command takes here, learned from how long it took here before.

`terminal`'s timeout field says "Seconds before the command is killed" and offers the
model no prior at all. Across one recorded session it guessed ten different values -- 15,
20, 30, 60, 90, 120, 180, 240, 300, 600 -- and left the field unset on 91 of 169 calls.
It cannot know how long *this* project's test suite takes. The harness can, because it
has already watched it run.

Two pure functions, no I/O: the caller supplies the samples.

**The classifier is not cadillac's.** Its `_cmd_kind` takes the first token of the
command, which works when commands are bare. ramp's are not: 44% of every command in the
archive starts with `cd`, because the model writes
`cd /home/dev-ai/development/meridian && npm run typecheck 2>&1 | tail -5`. Bucketing on
the first token would put `cd X && npm run build` and `cd X && ls` in one bucket and
learn a timeout that fits neither. Measured over all 618 recorded commands, this
version puts the largest bucket at 18% (from 44%) and lands 93% of commands in a
bucket with enough samples to derive from.
"""

from __future__ import annotations

import os
import re
import shlex
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

# Below this many samples the p95 is noise and the model's own guess is kept.
MIN_SAMPLES = 3
# Past runs are multiplied by this before becoming a ceiling. Generous on purpose: the
# cost of a timeout that is too short is a killed command and a wasted round, and the
# cost of one that is too long is bounded by the caller's ceiling.
SAFETY_FACTOR = 2.5

_SEGMENT = re.compile(r"&&|\|\||[;|]|\n")

# Not the command, just how you get to it.
_NAVIGATION = frozenset({"cd", "pushd", "popd", "export", "source", ".", "true", ":"})

# A trailing filter tells you nothing about how long the pipeline took -- `… | tail -5`
# is not a `tail` command. Preferred against only when nothing better is in the line.
_FILTERS = frozenset(
    {"tail", "head", "wc", "sort", "uniq", "cut", "tr", "tee", "less", "cat", "xargs"}
)

# Programs whose first argument is the thing that actually runs, and whose duration
# depends entirely on it: `npm run build` and `npm run lint` are not one bucket.
_RUNNERS = frozenset(
    {"npm", "npx", "yarn", "pnpm", "uv", "poetry", "pipenv", "python", "python3",
     "node", "bun", "cargo", "go", "make", "docker"}
)


def _unwrap(tokens: list[str]) -> str:
    """The program that determines how long this segment takes."""
    program = os.path.basename(tokens[0])
    if program not in _RUNNERS or len(tokens) < 2:
        return program

    # `-m` is the argument that matters, so flags cannot simply be discarded before
    # looking: stripping them turned `python3 -m pytest` into plain `python3`, which is
    # the bucket every ad-hoc `python3 -c` one-liner also lands in.
    if tokens[1] == "-m" and len(tokens) > 2:
        return f"py-{os.path.basename(tokens[2])}"
    rest = [t for t in tokens[1:] if not t.startswith("-")]
    if not rest:
        return program
    second = os.path.basename(rest[0])
    tokens = [tokens[0], *rest]
    if program in ("uv", "poetry", "pipenv") and second == "run" and len(tokens) > 2:
        return os.path.basename(tokens[2])
    if program == "npm" and second == "run" and len(tokens) > 2:
        return f"npm-{os.path.basename(tokens[2])}"
    if program == "npm" and second in ("test", "start"):
        return f"npm-{second}"
    if program in ("npx", "yarn", "pnpm", "cargo", "go", "docker", "make"):
        return f"{program}-{second}"
    return program


def command_kind(command: str) -> str:
    """A bucket key for ``command`` -- what it is, not where it was run.

    Returns ``"unknown"`` for anything with no recognisable program, which simply means
    no history accrues for it.
    """
    # Everything after a heredoc marker is data, not commands. Without this,
    # `cat > f.py <<'EOF'` followed by a python body bucketed as `import`, because `cat`
    # is only a placeholder and the first body line displaced it.
    head = (command or "").split("<<", 1)[0]

    best: str | None = None
    for segment in _SEGMENT.split(head):
        try:
            tokens = shlex.split(segment)
        except ValueError:  # unbalanced quotes; the model writes heredocs
            tokens = segment.split()
        tokens = [t for t in tokens if not t.startswith((">", "2>", "1>", "<"))]
        if not tokens:
            continue

        if os.path.basename(tokens[0]) in _NAVIGATION:
            continue
        program = _unwrap(tokens)
        # First real program wins, but a filter is only ever a placeholder.
        if best is None or (best in _FILTERS and program not in _FILTERS):
            best = program
    return best or "unknown"


def derive_timeout(
    requested: float,
    samples: Sequence[float],
    *,
    ceiling: float,
    min_samples: int = MIN_SAMPLES,
) -> float:
    """A timeout for this command, given how long it has taken before, in milliseconds.

    **Only ever raises ``requested``, never lowers it.** The model's value is the floor,
    so a cold workspace behaves exactly as it did before this existed, and a handful of
    fast runs can never shorten a command that is legitimately slow this time.
    """
    if len(samples) < min_samples:
        return requested

    ordered = sorted(samples)
    # p95 by index; with few samples this is simply the slowest observed.
    index = min(len(ordered) - 1, int(len(ordered) * 0.95))
    scaled = ordered[index] / 1000 * SAFETY_FACTOR
    return max(requested, min(ceiling, scaled))


@dataclass
class TimingCache:
    """Observed durations per command kind, for one session's workspace.

    Loaded once and refreshed every ``refresh_every`` calls rather than queried per
    command: the query is cheap, but running it before every `ls` is pointless. Held on
    the ``TerminalSession`` so it shares that object's lifetime and needs no invalidation
    when the workspace changes -- a different workspace gets a different session.
    """

    refresh_every: int = 20
    _samples: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    _since_refresh: int = 0
    _loaded: bool = False

    @property
    def stale(self) -> bool:
        return not self._loaded or self._since_refresh >= self.refresh_every

    def load(self, rows: Sequence[tuple[str, float]]) -> None:
        """Replace the cache from ``(command, elapsed_ms)`` pairs."""
        samples: dict[str, list[float]] = defaultdict(list)
        for command, elapsed in rows:
            samples[command_kind(command)].append(elapsed)
        self._samples = samples
        self._since_refresh = 0
        self._loaded = True

    def observe(self, command: str, elapsed_ms: float) -> None:
        """Fold in a run that just finished, so a long turn learns within itself."""
        self._samples[command_kind(command)].append(elapsed_ms)
        self._since_refresh += 1

    def timeout_for(self, command: str, requested: float, *, ceiling: float) -> float:
        return derive_timeout(
            requested, self._samples.get(command_kind(command), []), ceiling=ceiling
        )
