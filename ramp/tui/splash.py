"""The wordmark shown once, at the top of a new session.

Waive opened into a two-line card at the top of an otherwise empty screen. This fills a
little of that, says what the thing is called, and then scrolls away with everything
else -- it is the first row of the transcript, not a modal, so there is no dismissal
state to get wrong.

**Terminals cannot scale glyphs**, so "responsive" here means picking a layout that
fits and dropping to the next one down when it does not. Three tiers: wordmark with the
tagline beside it, wordmark alone, nothing. Below the last threshold the session card
renders exactly as it always did, which is already dense and readable, so the narrow
case costs nothing.

Every threshold is **computed from the art**. That is not fussiness: hermes prints its
logo at `term_width >= 95` while the logo is 101 columns wide, so between 95 and 100 it
wraps and the wordmark shatters -- and three of its four alternate logos wrap at every
width. A constant beside the art it describes will drift from it.

Half-block glyphs only (U+2580-U+259F). No braille -- of the four harnesses surveyed,
only one guards against terminals that render U+2800 as tofu, and the others gamble.
Nothing here needs a Nerd Font either; see the note in theme.py about the Private Use
Area.
"""

from __future__ import annotations

# W A I V E. Stored unpadded so no source line carries trailing whitespace, then squared
# off below -- a ragged row is exactly how art shatters.
_ROWS: tuple[str, ...] = (
    "█   █ █▀▀█ █ █   █ █▀▀▀",
    "█▄▀▄█ █▄▄█ █ ▀▄ ▄▀ █▀▀",
    "▀   ▀ ▀  ▀ ▀   ▀   ▀▀▀▀",
)

WIDTH = max(len(row) for row in _ROWS)
WORDMARK: tuple[str, ...] = tuple(row.ljust(WIDTH) for row in _ROWS)

TAGLINE = "A local-first agentic coding harness"

# Everything the card and the transcript take before a single glyph of art is drawn:
# `#transcript` padding (2 each side), the card border (1 each side), the card padding
# (1 each side), the scrollbar (1), and one spare column. hermes' Ink front-end
# subtracts a similar margin to avoid tripping terminal pending-wrap on an exact-edge
# row, which is a real thing and worth a column.
CHROME = 10

# The gap between the art and the tagline when they share a line.
GAP = 3

MIN_WIDTH = WIDTH + CHROME
TAGLINE_WIDTH = WIDTH + GAP + len(TAGLINE) + CHROME


def rows(width: int) -> list[tuple[str, str]]:
    """The wordmark for a terminal this wide, as (art, trailing) pairs.

    Split rather than joined so the caller can colour the mark and the tagline
    differently -- they are one line but not one thing. Empty when the art would not
    fit, which the card treats as "render as you always did".

    The tagline rides alongside the middle row rather than under the art: one fewer
    line, and it reads as part of the mark rather than a caption beneath it.
    """
    if width < MIN_WIDTH:
        return []
    if width < TAGLINE_WIDTH:
        return [(row, "") for row in WORDMARK]

    middle = len(WORDMARK) // 2
    return [
        (row, " " * GAP + TAGLINE if index == middle else "")
        for index, row in enumerate(WORDMARK)
    ]
