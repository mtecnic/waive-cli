"""Safe interpolation of model-derived text into markup.

Filenames, shell commands and search patterns all flow from the model into summary
lines. Interpolating them straight into a markup string means a path containing a
square bracket is parsed as a tag:

    f"[$ramp-muted]read {path}[/]"   with path = "src/[id]/page.tsx"

...silently swallows ``[id]`` and can leave the rest of the line mis-styled. The old
``_summary()`` did exactly this, and the redesign puts far more model-derived text on
screen, so it would have widened a latent bug into a common one.
"""

from __future__ import annotations

import re

from rich.markup import escape as _rich_escape

# What FTS5 snippet() wraps a match in. Deliberately non-greedy and bracket-free inside,
# so a snippet containing an unmatched bracket degrades to plain escaped text rather
# than swallowing the rest of the line.
_SNIPPET_MATCH = re.compile(r"(\[[^\[\]]*\])")


def safe(text: str) -> str:
    """Escape square brackets so ``text`` renders literally inside markup."""
    return _rich_escape(text)


def join(*parts: str, separator: str = " · ") -> str:
    """Join non-empty fragments with a separator, skipping blanks."""
    return separator.join(part for part in parts if part)


def highlight(text: str, role: str = "ramp-accent") -> str:
    """Escape ``text``, but turn ``[...]`` runs into markup in ``role``.

    SQLite's FTS5 ``snippet()`` marks the words it matched with literal square brackets,
    which is the one thing Rich markup cannot survive. Escaping the whole string keeps
    the line but loses the highlight; leaving it alone loses the line -- Rich parses
    ``[auth]`` as a tag and silently eats it. This does both jobs: the brackets become
    colour, everything else is escaped.
    """
    parts = []
    for fragment in _SNIPPET_MATCH.split(text):
        if fragment.startswith("[") and fragment.endswith("]") and len(fragment) > 1:
            parts.append(f"[${role}]{safe(fragment[1:-1])}[/]")
        else:
            parts.append(safe(fragment))
    return "".join(parts)
