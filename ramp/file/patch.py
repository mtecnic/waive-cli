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
- A match despite drifted indentation re-indents the replacement to the block it
  replaces, so the drift is not spliced into the file.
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

#: Said once, after the region when there is one. Two copies of the advice drifted apart
#: once already -- one of them still told the model to "read the file again", which is
#: precisely what the region above it exists to save.
_COPY_EXACTLY = "Copy the text you want to replace exactly, including its indentation."

_TAB_WIDTH = 4


class Strategy(StrEnum):
    """How a match was found, loosest last. Reported so the user can see what happened."""

    EXACT = "exact"
    TRAILING_WHITESPACE = "trailing-whitespace"
    INDENTATION = "indentation"
    SHIFTED_INDENT = "shifted-indent"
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
    #: `new_string` was rewritten in the matched block's indentation (tabs, depth).
    reindented: bool = False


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


def _indent_of(line: str) -> str:
    return line[: len(line) - len(line.lstrip("\t "))]


def _width(indent: str) -> int:
    return indent.count(" ") + indent.count("\t") * _TAB_WIDTH


def _base_indent(lines: list[str]) -> str:
    """The shallowest indent among the non-blank lines."""
    indents = [_indent_of(line) for line in lines if line.strip()]
    return min(indents, key=_width) if indents else ""


def _dedented(lines: list[str]) -> list[str]:
    """Lines with their common indent removed and the rest measured in columns."""
    base = _width(_base_indent(lines))
    return [
        " " * (_width(_indent_of(line)) - base) + line.strip() if line.strip() else ""
        for line in lines
    ]


def _find_shifted_indent(lines: list[str], needle: list[str], offsets: list[int]) -> list[Span]:
    """Match a block quoted at the wrong depth: the same shape, shifted as a whole.

    The commonest form of patch's commonest failure. A block quoted in a prompt or
    recalled from memory sits at column zero, or at four spaces, and the file has it
    nested two levels deep in tabs. `indentation` cannot see it -- it compares absolute
    widths -- and `all-whitespace` loses the relative structure that makes it safe.
    """
    if not needle or len(needle) > len(lines):
        return []
    target = _dedented(needle)
    head = needle[0].strip()
    if not head:
        return []
    width = len(needle)
    return [
        _line_span_to_span(offsets, index, index + width)
        for index in range(len(lines) - width + 1)
        if lines[index].strip() == head and _dedented(lines[index : index + width]) == target
    ]


def _reindent(new: str, needle: list[str], block: list[str]) -> str:
    """Rewrite ``new``'s indentation in the terms of the block it replaces.

    A match found despite drifted indentation would otherwise splice the drift into
    the file -- spaces into a tab-indented file, or a block at the wrong depth. Each
    line keeps its depth relative to the quoted block, re-expressed with the matched
    block's base indent and its character (tabs stay tabs). A replacement that reaches
    shallower than the quote is left verbatim: its intent is not a shift.
    """
    block_base = _base_indent(block)
    tabs = "\t" in "".join(_indent_of(line) for line in block if line.strip())
    needle_tabs = "\t" in "".join(_indent_of(line) for line in needle if line.strip())
    if block_base == _base_indent(needle) and tabs == needle_tabs:
        return new
    needle_base = _width(_base_indent(needle))
    new_lines = new.split("\n")
    written = [line for line in new_lines if line.strip()]
    if any(_width(_indent_of(line)) < needle_base for line in written):
        return new
    steps = sorted(
        {_width(_indent_of(line)) - needle_base for line in [*needle, *written] if line.strip()}
        - {0}
    )
    unit = steps[0] if steps else _TAB_WIDTH
    block_steps = sorted(
        {_width(_indent_of(line)) - _width(block_base) for line in block if line.strip()} - {0}
    )
    block_unit = block_steps[0] if block_steps else unit
    out: list[str] = []
    for line in new_lines:
        if not line.strip():
            out.append(line)
            continue
        levels, rest = divmod(_width(_indent_of(line)) - needle_base, unit)
        relative = "\t" * levels + " " * rest if tabs else " " * (levels * block_unit + rest)
        out.append(block_base + relative + line.lstrip("\t "))
    return "\n".join(out)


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


#: How much of the file one hint may quote. A hint the model can copy from is the whole
#: point of having one; a hint that quotes half the file costs more than the re-read it
#: saves, and rides in every later request until compaction.
HINT_MAX_CHARS = 1400

#: Lines of context above and below the matched region, so the model can see where it
#: sits without having to trust the region's edges.
HINT_MARGIN = 2

#: Candidate starts scored with the real (quadratic) ratio. The vote below proposes far
#: fewer than this in practice; the cap is what stops a pathological needle from turning
#: a refusal into a scan of the whole file.
HINT_CANDIDATES = 40

#: Below this, the region resembles the needle too little to be worth quoting -- the
#: model is better told plainly that the text is not there.
HINT_MIN_RATIO = 0.3

#: At or above this, the region is close enough that naming the differing lines helps
#: more than the region alone.
HINT_DIFF_RATIO = 0.6


#: A word in more than this share of the file's lines identifies nothing -- `def` in a
#: Python file, `const` in a bundle -- and scanning its postings is most of the cost.
HINT_COMMON_WORD = 0.2


def _word_lines(lines: list[str]) -> dict[str, list[int]]:
    """Which lines each word appears on, minus the words that are on most of them.

    Built once per hint. Without it the vote below is (file lines x needle lines) set
    intersections, which measured 1.5s on a 50,000-line file with a 40-line needle --
    on the failure path of the most frequently called tool there is.
    """
    index: dict[str, list[int]] = {}
    for number, line in enumerate(lines):
        for word in set(line.split()):
            index.setdefault(word, []).append(number)
    ceiling = max(1, int(len(lines) * HINT_COMMON_WORD))
    return {word: found for word, found in index.items() if len(found) <= ceiling}


def _candidate_starts(lines: list[str], needle: list[str]) -> list[tuple[int, float]]:
    """Where a region resembling ``needle`` might begin, by letting each needle line vote.

    Every non-blank needle line finds the file line it shares most words with and votes
    for the start that alignment implies (``found - its own index``). The winner is the
    offset the most lines agree on, which is what a single-line scorer could not do: it
    picked one line and centred a fixed window on it, and over 118 real misses the window
    was smaller than the text being replaced 87 times out of 97.
    """
    index = _word_lines(lines)
    votes: dict[int, float] = {}
    for position, needle_line in enumerate(needle):
        # Scored against the words that CAN identify a line, not every word: counting
        # pruned ones in the denominator makes a line of common tokens unmatchable, which
        # silently turned the hint off entirely on a file of near-identical lines.
        words = {word for word in needle_line.split() if word in index}
        if not words:
            continue
        counts: dict[int, int] = {}
        for word in words:
            for number in index[word]:
                counts[number] = counts.get(number, 0) + 1
        best_line = max(counts, key=lambda number: (counts[number], -number))
        matched = counts[best_line]
        if matched / len(words) < 0.5:
            continue
        # Weighted by how many words agreed, not by the share that did. A needle line
        # whose only identifying word is `def` matches at a share of 1.0, exactly like a
        # line that matched three words out of three -- so the two voted equally, ties
        # went to the earliest line, and a four-line needle for a function landed on a
        # block of dataclass fields near the top of the file.
        start = max(0, best_line - position)
        votes[start] = votes.get(start, 0.0) + matched
    ranked = sorted(votes.items(), key=lambda item: (-item[1], item[0]))
    return ranked[:HINT_CANDIDATES]


def _best_region(lines: list[str], needle: list[str]) -> tuple[int, float]:
    """The start line of the window most resembling ``needle``, and how much it does.

    Scored on the stripped text, because indentation is what the normalised strategies
    already tried and failed on -- by the time a hint is being written, whitespace alone
    is not what went wrong.
    """
    candidates = _candidate_starts(lines, needle)
    if not candidates:
        return -1, 0.0
    want = "\n".join(line.strip() for line in needle)
    matcher = difflib.SequenceMatcher(autojunk=False)
    matcher.set_seq2(want)
    # The VOTE decides, and the ratio only rejects. Ordering by the ratio instead put a
    # four-line needle for `def longest_run` on a block of dataclass fields, because
    # character similarity over a whole block is easily fooled by shared punctuation --
    # `= 0` three times over. How many of the needle's own lines found a home here is the
    # stronger signal, and it is the question actually being asked.
    scored: list[tuple[float, float, int]] = []
    for start, weight in candidates:
        window = lines[start : start + len(needle)]
        matcher.set_seq1("\n".join(line.strip() for line in window))
        ratio = matcher.ratio()
        if ratio >= HINT_MIN_RATIO:
            scored.append((weight, ratio, start))
    if not scored:
        return -1, 0.0
    weight, ratio, start = max(scored, key=lambda item: (item[0], item[1], -item[2]))
    return start, ratio


def _difference_note(needle: list[str], region: list[str]) -> str:
    """The lines that differ, when the region is close enough for that to be the point.

    Bounded hard: the region above is the thing to copy, and this only says where to
    look inside it.
    """
    changed = [
        line
        for line in difflib.unified_diff(
            [line.rstrip() for line in needle],
            [line.rstrip() for line in region],
            lineterm="",
            n=0,
        )
        if line[:1] in "+-" and not line.startswith(("---", "+++"))
    ]
    if not changed or len(changed) > 8:
        return ""
    shown = "\n".join(f"  {line[:110]}" for line in changed)
    return f"\nWhat differs (- yours, + the file's):\n{shown}"


def _nearest_hint(text: str, old: str) -> str:
    """What that region of the file actually says, so a miss costs a copy, not a re-read.

    Every real not-found in the mined corpus recovered the same way: re-read the file the
    model had just read, then retry with near-identical text. The information it went
    back for -- "what does that region actually look like" -- was in this process's
    memory the whole time.

    The first version of this pointed at three lines around the best-matching single
    line. Replayed over 118 real misses that was the wrong size and the wrong place: the
    needle was longer than the window shown 87 times out of 97, so the model could not
    copy the answer out of the hint and had to re-read anyway -- the exact round trip the
    hint exists to remove. The window is the needle's own length now, plus a margin, and
    it is not truncated, because a hint you cannot copy from is a slower re-read.
    """
    needle = [line for line in old.splitlines() if line.strip()]
    if not needle:
        return ""
    lines = text.splitlines()
    start, ratio = _best_region(lines, needle)
    if start < 0 or ratio < HINT_MIN_RATIO:
        return ""

    # Blank lines are dropped for scoring -- they identify nothing -- but they are part
    # of what is being replaced, so the WINDOW is the original's full height. Sizing it
    # by the non-blank count quotes a window shorter than the text it is answering
    # about, which is the failure this whole function was rewritten to end.
    span = max(len(old.splitlines()), len(needle))

    # The note is measured first so the cap bounds the WHOLE hint: this rides in every
    # later request until compaction, so "about 1400" has to mean it.
    low = max(0, start - HINT_MARGIN)
    high = min(len(lines), start + span + HINT_MARGIN)
    # Diffed against the window that is actually QUOTED, not the region inside it. The
    # region can start a line late, and then a needle line that is plainly there -- on
    # the line just above -- reads in the diff as missing from the file, contradicting
    # the text printed directly above it.
    shown_lines = [line for line in lines[low:high] if line.strip()]
    note = _difference_note(needle, shown_lines) if ratio >= HINT_DIFF_RATIO else ""
    quoted: list[str] = []
    header = f" The file reads this, at line {start + 1} -- copy from here:\n"
    budget = HINT_MAX_CHARS - len(note) - len(header)
    for number in range(low, high):
        rendered = f"{number + 1}: {lines[number]}"
        budget -= len(rendered) + 1
        if budget < 0:
            quoted.append(f"… ({high - number} more lines)")
            break
        quoted.append(rendered)

    return header + "\n".join(quoted) + note


def _not_found(text: str, old: str) -> PatchError:
    """The one refusal for a needle that is not there, written once.

    It was written twice, and the copies had already drifted: both told the model to
    "read the file again", which is what the region below them exists to save.
    """
    hint = _nearest_hint(text, old)
    joint = "\n" if hint else " "
    return PatchError("old_string was not found in the file." + hint + joint + _COPY_EXACTLY)


def find_match(text: str, old: str) -> tuple[Span, Strategy, int]:
    """Locate ``old`` in ``text``: the first span, the strategy used, and how many
    equally-good candidates that strategy found."""
    spans = _all_matches(text, old)
    if spans is None:
        raise _not_found(text, old)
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
        if strategy is Strategy.INDENTATION:
            # Precedence: a shifted block is a looser claim than an equal-width one,
            # and tighter than collapsing the whitespace inside lines.
            spans = _dedupe(_find_shifted_indent(lines, needle, offsets))
            if spans:
                return spans, Strategy.SHIFTED_INDENT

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

    if old.endswith("\n") and new.endswith("\n") and old.strip() and not _find_exact(text, old):
        # A block quoted with its final newline makes every line strategy demand a
        # blank line after it, gives `anchored-fuzzy` an empty last anchor, and lets
        # `blank-lines` splice the newline in as an extra one. It is part of both
        # sides, so it is dropped from both: the splice is the same edit.
        old, new = old[:-1], new[:-1]
    matches = _all_matches(text, old)
    if matches is None:
        raise _not_found(text, old)

    spans, strategy = matches

    if len(spans) > 1 and not replace_all:
        raise PatchError(
            f"old_string matches {len(spans)} places in {path} (via the "
            f"{strategy.value} strategy). Include more surrounding context to identify "
            "one uniquely, or set replace_all=true to change every occurrence."
        )

    targets = _non_overlapping(spans) if replace_all else [spans[0]]

    reindent = strategy is not Strategy.EXACT
    needle = old.split("\n")
    updated = text
    reindented = False
    for span in reversed(targets):  # right-to-left keeps earlier offsets valid
        replacement = (
            _reindent(new, needle, text[span.start : span.end].split("\n")) if reindent else new
        )
        reindented = reindented or replacement != new
        updated = updated[: span.start] + replacement + updated[span.end :]

    return PatchResult(
        text=updated,
        strategy=strategy,
        replacements=len(targets),
        span=targets[0],
        diff=unified_diff(text, updated, path),
        reindented=reindented,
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
