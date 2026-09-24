"""The one colour palette.

Before this module the TUI ran two colour systems at once: Textual design tokens in
CSS, and 83 hardcoded Rich names (`[dim]`, `[green]`, `[red]`) in Python strings. A
``Notice`` was coloured by both, and the same semantic could render as two different
hues depending on which path produced it.

Both mechanisms resolve the tokens below:

- **CSS** via ``App.get_css_variables``. Textual substitutes variables in a single
  pass, so a token whose value is itself ``$foreground`` reaches the parser unresolved
  and every rule using it fails. ``resolve()`` therefore expands the base reference
  against the live theme first. Textual still fails CSS parsing at startup if a
  referenced variable is missing, so a typo is a crash on launch rather than a
  silently uncoloured line.
- **Markup** via ``Content.from_markup("[$ramp-muted]…[/]")``, resolved at render time
  against the same table.

The palette is deliberately small. Reading the three reference TUIs, two foreground
colours carry roughly 85% of a transcript; everything else is diff rendering. Greys are
expressed as a percentage of ``$foreground`` so they track light and dark themes instead
of being two hardcoded ladders.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from textual.color import Color
from textual.theme import Theme

# The surface ramp draws on.
#
# A registered Theme rather than CSS overrides, and that distinction is load-bearing:
# resolve() below blends the greys against `surface`, so a background set in CSS would
# leave muted and faint blended against the *old* ground and reading wrong. Setting it
# here means one object re-skins the transcript, dialogs, lane, todo panel and status bar
# together, because every role below is derived from `foreground` and `primary`.
RAMP_THEME: Final[Theme] = Theme(
    name="ramp",
    background="#11151f",
    surface="#171c28",
    panel="#1f2633",
    boost="#232b3a",
    primary="#8fb6ff",
    secondary="#7aa2d6",
    accent="#8fb6ff",
    foreground="#d7dce5",
    success="#7fd8a0",
    warning="#f0c07a",
    error="#e88b9a",
    dark=True,
)


# Glyphs, kept next to the colours for the same reason: one table so a mark means the
# same thing everywhere it appears.
#
# Every one of these is in the widely-covered range. The mockup's per-skill Nerd Font
# icons are not: `fc-list :charset=E0B0` and `F0219` return zero fonts on this machine,
# so they would render as boxes. A test pins this set.
MARKS: Final[dict[str, str]] = {
    "code": "◆",
    "model": "◈",
    "ops": "⚙",
    "workflow": "▸",
    "integration": "▪",
    "list": "≡",
    "state": "●",
}


def mark(kind: str) -> str:
    """The glyph for a category, or a neutral dot."""
    return MARKS.get(kind, "·")


def pill(role: str, text: str) -> str:
    """A filled badge: dark text on a role colour.

    The shoulders are literal spaces inside the tag, not CSS padding -- padding is
    painted with the *widget's* background, so a padded pill gets the wrong colour down
    its sides. Verified by reading the rendered pixels.
    """
    return f"[$ramp-ink on {token(role)}] {text} [/]"


# Roles, not colours. Call sites name meaning; only this table names hue.
TOKENS: Final[dict[str, str]] = {
    # Body text. The default; most of the transcript.
    "ramp-text": "$foreground",
    # Secondary: summaries, completed work, anything settled.
    "ramp-muted": "$foreground 60%",
    # Tertiary: punctuation, rules, parenthetical counts.
    "ramp-faint": "$foreground 30%",
    # The single accent. Interactive affordances and the current item, nothing else.
    "ramp-accent": "$primary",
    # Reserved. Success is NOT ordinary tool completion -- see RESERVED below.
    "ramp-success": "$success",
    "ramp-error": "$error",
    "ramp-warning": "$warning",
    # Text drawn *on* a filled pill, so it needs the background's darkness rather than
    # the foreground's lightness.
    "ramp-ink": "$background",
}

# Why success and error are reserved rather than freely available:
#
# A green tick on every successful tool row is most of what reads as "nerdy", and it
# spends the one colour that should mean "this mattered". Green and red appear only for
# the events below; everything else lives in the two greys.
RESERVED: Final[dict[str, tuple[str, ...]]] = {
    "ramp-success": (
        "a turn that changed files",
        "a /goal verification that passed",
        "an applied /undo",
        "a completed task in the todo panel",
    ),
    "ramp-error": (
        "ToolResult.is_error",
        "a non-zero exit code",
        "a fatal ErrorEvent",
    ),
}


def resolve(base: Mapping[str, str]) -> dict[str, str]:
    """Expand the palette against a theme's own variables.

    Each token is ``<theme-variable> [alpha]``; the variable is looked up in ``base``
    so the greys track whatever theme is active instead of being a second hardcoded
    ladder that drifts out of step in light mode.
    """
    ground = _colour(base.get("surface") or base.get("background") or "#000000")
    expanded: dict[str, str] = {}
    for name, spec in TOKENS.items():
        ref, _, alpha = spec.partition(" ")
        value = base.get(ref.removeprefix("$"), ref)
        if not alpha:
            expanded[name] = value
            continue
        # Blended to an opaque colour rather than left as "#e0e0e0 60%". CSS can apply
        # that alpha because it knows what is behind the text; markup cannot, so an
        # alpha token rendered inside a widget title came out at FULL brightness --
        # which is how the first pass at this shipped a palette where nothing was grey.
        share = int(alpha.rstrip("%")) / 100
        expanded[name] = _colour(value).blend(ground, 1 - share).hex
    return expanded


def _colour(value: str) -> Color:
    """Parse a theme value, tolerating anything Textual can hand back."""
    try:
        return Color.parse(value)
    except Exception:  # pragma: no cover - only reachable via an exotic custom theme
        return Color(128, 128, 128)


def token(role: str) -> str:
    """Markup tag for a role, e.g. ``token("muted")`` -> ``"$ramp-muted"``.

    Accepts the bare role or the full token name, so both read naturally at call sites.
    """
    name = role if role.startswith("ramp-") else f"ramp-{role}"
    if name not in TOKENS:
        raise KeyError(f"unknown colour role {role!r}; known: {', '.join(sorted(TOKENS))}")
    return f"${name}"


def styled(role: str, text: str) -> str:
    """Wrap ``text`` in a role's markup.

    Note this does NOT escape ``text``. For anything model-derived -- a filename, a
    shell command -- use ``ramp.tui.markup.safe`` instead: a path containing a square
    bracket would otherwise be parsed as markup and break the line.
    """
    return f"[{token(role)}]{text}[/]"
