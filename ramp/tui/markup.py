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

from rich.markup import escape as _rich_escape


def safe(text: str) -> str:
    """Escape square brackets so ``text`` renders literally inside markup."""
    return _rich_escape(text)


def join(*parts: str, separator: str = " · ") -> str:
    """Join non-empty fragments with a separator, skipping blanks."""
    return separator.join(part for part in parts if part)
