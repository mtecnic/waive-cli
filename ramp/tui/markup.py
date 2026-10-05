"""Safe interpolation of model-derived text into markup.

Filenames, shell commands and search patterns all flow from the model into summary
lines. Interpolating them straight into a markup string means a path containing a
square bracket is parsed as a tag:

    f"[$ramp-muted]read {path}[/]"   with path = "src/[id]/page.tsx"

...silently swallows ``[id]`` and can leave the rest of the line mis-styled. The old
``_summary()`` did exactly this, and the redesign puts far more model-derived text on
screen, so it would have widened a latent bug into a common one.

**The escape is Textual's rule, not Rich's.** This used ``rich.markup.escape``, which
escapes only a bracket that opens something Rich would read as a tag -- ``[`` followed
by a letter, ``#``, ``/`` or ``@``. Textual 8 parses markup itself and reads more as a
tag than that: a model's shell command containing
``args: ["--no-sandbox","--autoplay-policy=no-user-gesture-required"]`` passed through
the old escape untouched and crashed the TUI with ``MarkupError: Expected markup
value``, mid-session. Textual's own ``escape`` has the same gap. Textual's parser
consumes exactly one backslash before a ``[`` and treats every other backslash
literally, so a backslash before *every* bracket is a complete escape -- checked
against the parser over 50,000 random strings of brackets, backslashes, tags and
quotes, with no mismatch.
"""

from __future__ import annotations

import re

# What FTS5 snippet() wraps a match in. Deliberately non-greedy and bracket-free inside,
# so a snippet containing an unmatched bracket degrades to plain escaped text rather
# than swallowing the rest of the line.
_SNIPPET_MATCH = re.compile(r"(\[[^\[\]]*\])")


def safe(text: str) -> str:
    """Escape every square bracket so ``text`` renders literally inside Textual markup."""
    return text.replace("[", "\\[")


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
