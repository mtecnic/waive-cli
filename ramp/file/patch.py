"""Fuzzy find-and-replace (ARCH.md §6).

This is the highest-leverage tool in a coding agent and the easiest to get
catastrophically wrong. The previous implementation of this project claimed nine
strategies; one worked, four were hardcoded to return zero matches, and three computed
a match position and then discarded it, splicing the replacement over the first N lines
of the file wherever the match actually was. Line-ending preservation was a literal
``pass``, so editing any CRLF file destroyed it from byte zero.

The design here makes that class of bug hard to express:

- Every strategy returns a **character span into the original text**. There is one
  splice function and it takes a span, so a strategy cannot report a position it did
  not find. Line-oriented strategies convert their line spans through one shared
  helper.
- Strategies are ordered exact to loose; the first that matches wins. Each is
  independently tested. A strategy that cannot be made to work is deleted, not stubbed.
- An ambiguous match is an **error**, never a silent pick of the first occurrence.
- Encoding is captured before and restored after via ``TextForm``.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

# Below this ratio a fuzzy candidate is not considered a match at all.
FUZZY_THRESHOLD = 0.85

_TAB_WIDTH = 4


class Strategy(StrEnum):
    """How a match was found, loosest last. Reported so the user can see what happened."""

    EXACT = "exact"
    TRAILING_WHITESPACE = "trailing-whitespace"
    INDENTATION = "indentation"
    INNER_WHITESPACE = "inner-whitespace"
    ALL_WHITESPACE = "all-whitespace"
    BLANK_LINES = "blank-lines"
    ANCHORED_FUZZY = "anchored-fuzzy"


class PatchError(Exception):
    """A patch could not be applied. The message is written for the model to act on."""


@dataclass(frozen=True, slots=True)
class Span:
    """A character range in the original text."""

    start: int
    end: int


@dataclass(slots=True)
class PatchResult:
    text: str
    strategy: Strategy
    replacements: int
    span: Span
    diff: str


# --- exact substring matching -----------------------------------------------------


def _find_exact(text: str, old: str) -> list[Span]:
    """Plain substring search.

    Handles both a fragment inside one line and a multi-line block, which is why it
    runs before any line-oriented strategy.
    """
    spans: list[Span] = []
    cursor = 0
    while True:
        index = text.find(old, cursor)
        if index == -1:
            return spans
        spans.append(Span(index, index + len(old)))
        cursor = index + 1  # allow detection of overlapping occurrences


# --- line-oriented matching -------------------------------------------------------


def _norm_trailing(line: str) -> str:
    return line.rstrip()


def _norm_indentation(line: str) -> str:
    stripped = line.lstrip("\t ")
    indent = line[: len(line) - len(stripped)]
    return " " * (indent.count(" ") + indent.count("\t") * _TAB_WIDTH) + stripped.rstrip()


def _norm_inner(line: str) -> str:
    """Collapse runs of internal whitespace, preserving the indent width."""
    stripped = line.strip()
    indent = len(line) - len(line.lstrip())
    return " " * indent + re.sub(r"\s+", " ", stripped)


def _norm_all_whitespace(line: str) -> str:
    return re.sub(r"\s+", "", line)


Normaliser = Callable[[str], str]

# Ordered exact -> loose; this is the precedence order.
_LINE_STRATEGIES: list[tuple[Strategy, Normaliser]] = [
    (Strategy.TRAILING_WHITESPACE, _norm_trailing),
    (Strategy.INDENTATION, _norm_indentation),
    (Strategy.INNER_WHITESPACE, _norm_inner),
    (Strategy.ALL_WHITESPACE, _norm_all_whitespace),
]


def _line_offsets(lines: list[str]) -> list[int]:
    """Start offset of each line in ``"\\n".join(lines)``, plus a terminating offset."""
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line) + 1)
    return offsets


def _line_span_to_span(offsets: list[int], start_line: int, end_line: int) -> Span:
    """Convert an inclusive-exclusive line range to a character span.

    The single place a line position becomes a character position. Everything
    line-oriented funnels through here, which is what makes an
    off-by-a-whole-file error impossible.
    """
    start = offsets[start_line]
    end = offsets[end_line] - 1 if end_line > start_line else start
    return Span(start, max(start, end))


def _find_normalised(
    lines: list[str], needle: list[str], normalise: Normaliser, offsets: list[int]
) -> list[Span]:
    if not needle or len(needle) > len(lines):
        return []

    target = [normalise(line) for line in needle]
    haystack = [normalise(line) for line in lines]
    width = len(target)

    return [
        _line_span_to_span(offsets, index, index + width)
        for index in range(len(haystack) - width + 1)
        if haystack[index : index + width] == target
    ]


def _find_blank_lines(lines: list[str], needle: list[str], offsets: list[int]) -> list[Span]:
    """Match ignoring runs of blank lines on either side.

    Separate from the normalised strategies because it changes line *counts*, so a
    fixed-width window comparison cannot express it.
    """
    meaningful = [line.strip() for line in needle if line.strip()]
    if not meaningful:
        return []

    spans: list[Span] = []
    for start in range(len(lines)):
        if not lines[start].strip():
            continue

        cursor = start
        matched = 0
        while cursor < len(lines) and matched < len(meaningful):
            current = lines[cursor]
            if not current.strip():
                cursor += 1
                continue
            if current.strip() != meaningful[matched]:
                break
            matched += 1
            cursor += 1

        if matched == len(meaningful):
            spans.append(_line_span_to_span(offsets, start, cursor))
    return spans


def _find_anchored_fuzzy(lines: list[str], needle: list[str], offsets: list[int]) -> list[Span]:
    """Last resort: anchor on the first and last line, score the block between.

    Requiring both anchors to match exactly (after stripping) stops a fuzzy match
    wandering into unrelated code -- the failure mode of a plain similarity scan.
    """
    if len(needle) < 2:
        return []

    first, last = needle[0].strip(), needle[-1].strip()
    if not first or not last:
        return []

    joined = "\n".join(line.strip() for line in needle)
    scored: list[tuple[float, Span]] = []

    for start in range(len(lines)):
        if lines[start].strip() != first:
            continue
        for end in range(start + 1, min(len(lines), start + len(needle) * 3)):
            if lines[end].strip() != last:
                continue
            candidate = "\n".join(line.strip() for line in lines[start : end + 1])
            ratio = difflib.SequenceMatcher(None, joined, candidate).ratio()
            if ratio >= FUZZY_THRESHOLD:
                scored.append((ratio, _line_span_to_span(offsets, start, end + 1)))
            break  # nearest closing anchor only

    if not scored:
        return []

    best = max(score for score, _ in scored)
    # Near-ties are genuinely ambiguous and must be reported as such.
    return [span for score, span in scored if score >= best - 0.01]


# --- public API -------------------------------------------------------------------


def _nearest_hint(text: str, old: str) -> str:
    """The closest-looking region, so a miss becomes a diff instead of a re-read.

    Every real not-found in the mined corpus recovered the same way: re-read the file
    the model had just read, then retry with near-identical text. The information it
    went back for -- "what does that region actually look like" -- was in this
    process's memory the whole time. Cheap heuristic: score lines by word overlap
    with the needle's first line; perfection is not required, a pointer is.
    """
    first = next((line.strip() for line in old.splitlines() if line.strip()), "")
    if not first:
        return ""
    words = set(first.split())
    if not words:
        return ""
    best_score, best_line = 0.0, 0
    for number, line in enumerate(text.splitlines(), start=1):
        overlap = len(words & set(line.split()))
        if overlap == 0:
            continue
        score = overlap / len(words)
        if score > best_score:
            best_score, best_line = score, number
    if best_score < 0.5:
        return ""
    lines = text.splitlines()
    lo, hi = max(0, best_line - 2), min(len(lines), best_line + 1)
    shown = "\n".join(f"{n + 1}: {lines[n][:120]}" for n in range(lo, hi))
    return f" Closest match near line {best_line}:\n{shown}"


def find_match(text: str, old: str) -> tuple[Span, Strategy, int]:
    """Locate ``old`` in ``text``: the first span, the strategy used, and how many
    equally-good candidates that strategy found."""
    spans = _all_matches(text, old)
    if spans is None:
        raise PatchError(
            "old_string was not found in the file."
            + _nearest_hint(text, old)
            + " Copy the exact text you want to replace, including its indentation."
        )
    found, strategy = spans
    return found[0], strategy, len(found)


def _all_matches(text: str, old: str) -> tuple[list[Span], Strategy] | None:
    exact = _find_exact(text, old)
    if exact:
        return _dedupe(exact), Strategy.EXACT

    lines = text.split("\n")
    needle = old.split("\n")
    offsets = _line_offsets(lines)

    for strategy, normalise in _LINE_STRATEGIES:
        spans = _dedupe(_find_normalised(lines, needle, normalise, offsets))
        if spans:
            return spans, strategy

    for strategy, finder in (
        (Strategy.BLANK_LINES, _find_blank_lines),
        (Strategy.ANCHORED_FUZZY, _find_anchored_fuzzy),
    ):
        spans = _dedupe(finder(lines, needle, offsets))
        if spans:
            return spans, strategy

    return None


def _dedupe(spans: list[Span]) -> list[Span]:
    seen: set[tuple[int, int]] = set()
    unique: list[Span] = []
    for span in spans:
        key = (span.start, span.end)
        if key not in seen:
            seen.add(key)
            unique.append(span)
    return unique


def _non_overlapping(spans: list[Span]) -> list[Span]:
    kept: list[Span] = []
    for span in sorted(spans, key=lambda s: s.start):
        if not kept or span.start >= kept[-1].end:
            kept.append(span)
    return kept


def apply_patch(
    text: str, old: str, new: str, *, replace_all: bool = False, path: str = "file"
) -> PatchResult:
    """Replace ``old`` with ``new`` in ``text``.

    Both the input and the returned text use ``\\n`` only; the caller restores the
    file's original encoding via ``TextForm``.
    """
    if not old:
        raise PatchError("old_string must not be empty; use write_file to create a file")
    if old == new:
        raise PatchError(
            "old_string and new_string are identical; nothing to change. If you meant "
            "to verify an edit you already made, re-read the file instead of re-sending it."
        )

    matches = _all_matches(text, old)
    if matches is None:
        raise PatchError(
            "old_string was not found in the file."
            + _nearest_hint(text, old)
            + " Copy the exact text you want to replace, including its indentation."
        )

    spans, strategy = matches

    if len(spans) > 1 and not replace_all:
        raise PatchError(
            f"old_string matches {len(spans)} places in {path} (via the "
            f"{strategy.value} strategy). Include more surrounding context to identify "
            "one uniquely, or set replace_all=true to change every occurrence."
        )

    targets = _non_overlapping(spans) if replace_all else [spans[0]]

    updated = text
    for span in reversed(targets):  # right-to-left keeps earlier offsets valid
        updated = updated[: span.start] + new + updated[span.end :]

    return PatchResult(
        text=updated,
        strategy=strategy,
        replacements=len(targets),
        span=targets[0],
        diff=unified_diff(text, updated, path),
    )


def unified_diff(before: str, after: str, path: str = "file") -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=3,
        )
    )
