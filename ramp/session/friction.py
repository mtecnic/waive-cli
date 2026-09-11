"""What the harness costs the model, read back out of the store.

`evals/` measures whether the model can do the task. Nothing measured whether ramp let
it -- and the store had been answering that question, unasked, for a fortnight: 40
sessions had entered plan mode and the `plans` table held exactly one row, from a
synthetic fixture. The failure that produced that number (a shell allowlist refusing a
whole command line for one unrecognised part) was found by a human reading a transcript,
not by any instrument here.

So this is the complement to `ramp usage`, which counts what the *provider* cost. Every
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

#: How much of a refusal is kept as its grouping key. The tail of these messages carries
#: the path or the command, which is exactly what must NOT split one recurring refusal
#: into forty singletons.
KEY_CHARS = 70

#: Absolute paths, and filenames with a known source extension. Truncating the tail is
#: not enough on its own: half these refusals lead with the path
#: (`/usr/bin is outside the workspace root ...`), so the variable part is at the front
#: and every occurrence ranked as its own row.
_PATH = re.compile(r"(?<![\w/])/[^\s,;:'\"]{2,}")
_FILE = re.compile(
    r"\b[\w.-]+\.(?:py|pyi|ts|tsx|js|jsx|md|json|toml|ya?ml|txt|rs|go|java|rb|sh|cfg|ini)\b"
)


@dataclass(slots=True)
class FrictionReport:
    """One window of harness friction. Every field is a count of rows that exist."""

    since: str
    sessions: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    #: Sessions whose very last message is a failed tool call: the model never got to
    #: answer. The single strongest "this session was wasted" signal in the store.
    dead_end_sessions: int = 0
    #: The longest run of consecutive failures within one session, and where.
    longest_error_run: int = 0
    longest_error_run_session: str = ""
    plan_sessions: int = 0
    plans_proposed: int = 0
    plans_approved: int = 0
    errors_by_kind: list[tuple[str, int]] = field(default_factory=list)
    top_refusals: list[tuple[str, int]] = field(default_factory=list)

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


def refusal_key(content: str) -> str:
    """A grouping key for one refusal, with the variable tail cut off.

    Truncation is the whole mechanism: `'uv' is not on the read-only list` and
    `'tmux' is not on the read-only list` must stay separate, while the same refusal
    naming forty different paths must not.
    """
    detail = content[content.index("]") + 1 :].strip() if "]" in content else content.strip()
    detail = _PATH.sub("<path>", detail)
    detail = _FILE.sub("<file>", detail)
    return detail[:KEY_CHARS].rstrip()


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


def rank(counts: dict[str, int], limit: int = TOP_N) -> list[tuple[str, int]]:
    """Highest first, then alphabetically so equal counts do not shuffle between runs."""
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:limit]
