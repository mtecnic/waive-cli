"""What the harness costs the model, read back out of the store.

`evals/` measures whether the model can do the task. Nothing measured whether ramp let
it -- and the store had been answering that question, unasked, for a fortnight: 40
sessions had entered plan mode and the `plans` table held exactly one row, from a
synthetic fixture. The failure that produced that number (a shell allowlist refusing a
whole command line for one unrecognised part) was found by a human reading a transcript,
not by any instrument here.

So this is the complement to `waive usage`, which counts what the *provider* cost. Every
number below already existed as rows; the report only groups them.

The one derived quantity is the consecutive-error run, computed in Python rather than
SQL: it is a per-session scan, the window bounds the rows, and a window function
expressing "longest run of is_error=1 with no success between" is harder to read than
the loop. It is here rather than in `store.py` so it can be tested without a database.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

#: How many distinct entries each ranked list carries. Long enough to show a pattern,
#: short enough that the table stays readable in a terminal.
TOP_N = 8

#: How much of a failure message is kept as its grouping key. The tail carries the path
#: or the command, which is exactly what must NOT split one recurring failure into forty
#: singletons.
KEY_CHARS = 70

#: A failure that belongs to the COMMAND, not to the harness. `terminal` marks any
#: non-zero exit as an error, which is right for the model -- a failing test is exactly
#: what it should notice -- and wrong for this report: 187 of 776 "failures" in this
#: store were a failing test, a type error or a timeout. That is the work, not friction,
#: and counting it here overstated the error rate by about a quarter.
#:
#: Matched on the two prefixes `terminal` actually writes rather than on "has no
#: `[kind]` prefix": three unprefixed rows here are genuine harness errors, including one
#: from the doom loop's old vetoing behaviour.
COMMAND_FAILURE_PREFIXES = ("Exit code:", "Command timed out after")


def is_command_failure(content: str) -> bool:
    """Whether this failure is the command's own, rather than the harness refusing."""
    return content.startswith(COMMAND_FAILURE_PREFIXES)


#: Absolute paths, and filenames with a known source extension. Truncating the tail is
#: not enough on its own: half these messages lead with the path
#: (`/usr/bin is outside the workspace root ...`), so the variable part is at the front
#: and every occurrence ranked as its own row.
_PATH = re.compile(r"(?<![\w/])/[^\s,;:'\"]{2,}")
_FILE = re.compile(
    r"\b[\w.-]+\.(?:py|pyi|ts|tsx|js|jsx|md|json|toml|ya?ml|txt|rs|go|java|rb|sh|cfg|ini)\b"
)


@dataclass(slots=True)
class Ranked:
    """One ranked row: what, how often, and -- decisively -- when it last happened.

    A count with no date on it is how a solved problem stays at the top of a table. The
    first real use of this report ranked `old_string was not found in the file` first
    with 114, and every one of them predated the fix that landed on 2026-08-29: the rate
    had already fallen from 7.3% to 2.3% and the number said nothing about it. `last` is
    what makes a fossil legible as a fossil.
    """

    key: str
    count: int
    first: str
    last: str


@dataclass(slots=True)
class FrictionReport:
    """One window of harness friction. Every field is a count of rows that exist."""

    since: str
    sessions: int = 0
    tool_calls: int = 0
    #: Failures the HARNESS produced: a refusal, bad arguments, a missing file. Not a
    #: command the model ran that returned non-zero -- that is counted separately.
    tool_errors: int = 0
    #: Non-zero exits and timeouts from commands the model chose to run.
    command_failures: int = 0
    #: Sessions whose very last message is a failed tool call: the model never got to
    #: answer. The single strongest "this session was wasted" signal in the store.
    dead_end_sessions: int = 0
    #: The longest run of consecutive failures within one session, and where.
    longest_error_run: int = 0
    longest_error_run_session: str = ""
    plan_sessions: int = 0
    plans_proposed: int = 0
    plans_approved: int = 0
    errors_by_kind: list[Ranked] = field(default_factory=list)
    #: The most repeated failure MESSAGES, across every kind rather than refusals only.
    #: Ranking refusals alone hid the largest single failure in this store --
    #: `old_string was not found in the file`, 114 of them -- inside the
    #: `invalid_arguments` bar of the table above, where nothing named it.
    top_failures: list[Ranked] = field(default_factory=list)

    @property
    def error_rate(self) -> float:
        return self.tool_errors / self.tool_calls if self.tool_calls else 0.0

    @property
    def plan_conversion(self) -> float:
        """Plans approved per session that entered plan mode. The number that was 1/40."""
        return self.plans_approved / self.plan_sessions if self.plan_sessions else 0.0


def error_kind(content: str) -> str:
    """The kind out of a tool result's `[kind] detail` prefix."""
    if content.startswith("[") and "]" in content:
        return content[1 : content.index("]")]
    return "unknown"


def failure_key(content: str) -> str:
    """A grouping key for one failure, with the variable parts cut off.

    Truncation is the whole mechanism: `'uv' is not on the read-only list` and
    `'tmux' is not on the read-only list` must stay separate, while the same refusal
    naming forty different paths must not.
    """
    # Only a LEADING `[kind]` is a prefix. Splitting on the first `]` wherever it fell
    # emptied the key for every shell failure -- `Exit code: 2\n[no output]` has its
    # bracket at the end -- and 20 unrelated failures ranked as one blank row.
    detail = content[content.index("]") + 1 :] if content.startswith("[") and "]" in content else content
    detail = _PATH.sub("<path>", detail)
    detail = _FILE.sub("<file>", detail)
    # One line: a key is a table cell, and these messages run to paragraphs.
    return " ".join(detail.split())[:KEY_CHARS].rstrip()


def longest_run(rows: Iterable[tuple[str, int]]) -> tuple[int, str]:
    """The longest run of consecutive failures in one session, and that session.

    ``rows`` is ``(session_id, is_error)`` in message order. A success breaks the run;
    a different session starts a new one.
    """
    best, best_session = 0, ""
    current, session = 0, ""
    for row_session, is_error in rows:
        if row_session != session:
            session, current = row_session, 0
        current = current + 1 if is_error else 0
        if current > best:
            best, best_session = current, row_session
    return best, best_session


def rank(seen: dict[str, tuple[int, str, str]], limit: int = TOP_N) -> list[Ranked]:
    """Highest first, then alphabetically so equal counts do not shuffle between runs.

    ``seen`` maps a key to ``(count, first timestamp, last timestamp)``.
    """
    ordered = sorted(seen.items(), key=lambda item: (-item[1][0], item[0]))
    return [
        Ranked(key=key, count=count, first=first, last=last)
        for key, (count, first, last) in ordered[:limit]
    ]


def tally(seen: dict[str, tuple[int, str, str]], key: str, when: str) -> None:
    """Count one occurrence of ``key`` at ``when``, keeping the first and last."""
    count, first, last = seen.get(key, (0, when, when))
    seen[key] = (count + 1, min(first, when), max(last, when))
