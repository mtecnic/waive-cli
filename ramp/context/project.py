"""Project instruction files (ARCH.md §5).

Picks up the conventions files a repository already carries, so ramp respects a
project's rules without the user restating them. Reads the same files other agents
use, on the principle that a repo should not need one instruction file per tool.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

# Checked in order; all that exist are included.
PROJECT_FILES = (
    "AGENTS.md",
    "CLAUDE.md",
    "RAMP.md",
    ".cursorrules",
    ".github/copilot-instructions.md",
)

#: The floor, and what this used to be unconditionally. A project's conventions are the
#: strongest thing in the prompt -- measured across 172 working sessions, a workdir with
#: one of these files loaded a skill 6% of the time against 18% without, because the
#: instructions already answered what a skill would have -- and a flat 12,000 characters
#: threw away most of them. This repo's own CLAUDE.md is 35,646 characters: two thirds
#: went, silently, and what went was the half that carries the hard-won part (every
#: numbered invariant, the gate scripts, render-before-believing).
MIN_FILE_CHARS = 12_000
#: Kept as the default for callers that do not know the window yet, so nothing gets
#: *less* than it had before this became budget-aware.
MAX_FILE_CHARS = MIN_FILE_CHARS
#: Never more than this from one file however large the window, because a project file is
#: not the only thing in the prompt and a 262k box would otherwise let one document
#: crowd out memory, the skill index and the conversation.
CEILING_FILE_CHARS = 60_000


@dataclass(frozen=True, slots=True)
class Truncated:
    """One file that did not fit, and by how much."""

    name: str
    kept: int
    total: int

    def describe(self) -> str:
        return f"{self.name} truncated: {self.kept:,} of {self.total:,} chars"


@dataclass(slots=True)
class ProjectInstructions:
    files: dict[str, str]
    #: Files the cap cut. Carried rather than logged and forgotten: silent truncation of
    #: the most authoritative text in the prompt is the failure this exists to surface.
    truncated: tuple[Truncated, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.files

    def render(self) -> str:
        blocks = []
        for name, content in self.files.items():
            blocks.append(f"--- {name} ---\n{content.strip()}")
        return "\n\n".join(blocks)


def companion(name: str) -> str | None:
    """The private overlay beside a project file: `CLAUDE.md` -> `CLAUDE.local.md`.

    Claude Code's convention, and where machine-specific truth actually lives -- LAN
    addresses, which box is which, anything untracked. ramp read the tracked file and
    ignored its companion, so the facts most specific to *this* machine were the ones it
    could not see. Only for `.md` files: `.cursorrules` has no such convention.
    """
    return f"{name[:-3]}.local.md" if name.endswith(".md") else None


#: What a *read-only* subagent gets of a project file. Fixed, not a share of the window,
#: because the limit is relevance rather than room: a subagent asked one narrow question
#: needs to know what the project is and how to run it, not the archive's append-only
#: rules or the twenty-one invariants. Measured against this repo's own CLAUDE.md, 4,000
#: characters reaches the end of "Ground truth about the environment" (which starts at
#: 1,648 and runs to 3,291) -- the project, its commands, and the environment facts a
#: stranger would otherwise get wrong. "Architecture" is 10,000 characters by itself and
#: begins after that.
#:
#: Why it matters: the read-only subagent prompt is built to be thin -- its memory and
#: skill index are stripped for cost -- and project instructions were not, so they were
#: 20,393 of its 23,575 characters. 86% of a prompt designed to be cheap.
SUBAGENT_FILE_CHARS = 4_000

#: A project file may contribute this fraction of the window, in characters. Chosen from
#: the arithmetic rather than by feel: on the default 65,536-token cap it allows 19,660
#: characters, which takes the whole frozen prompt from 39,458 to about 47,100 -- roughly
#: 15,700 tokens, a quarter of the window -- and still leaves near 33,000 tokens of
#: conversation once `max_response_tokens` has its floor. A sixth would fit this repo's
#: CLAUDE.md almost whole and take 30% of the window, which is too much to spend on one
#: document when the same store recorded 273 context overflows in 52 minutes.
WINDOW_SHARE = 10


def budget_for(window: int | None, chars_per_token: float) -> int:
    """How many characters one project file may contribute, given the model's window.

    A share rather than a constant, because the fixed 12,000 was tuned for no window in
    particular and silently discarded two thirds of a real project's conventions. Floored
    at the old value so no configuration is worse off, and capped so a 262k box cannot
    let one document crowd out memory, the skill index and the conversation.
    """
    if not window:
        return MIN_FILE_CHARS
    room = int(window * chars_per_token / WINDOW_SHARE)
    return max(MIN_FILE_CHARS, min(room, CEILING_FILE_CHARS))


def load(root: Path, *, max_chars: int = MAX_FILE_CHARS) -> ProjectInstructions:
    """Read project instruction files from ``root``, nearest first.

    Each file is read with its `.local.md` companion straight after it, so a private
    overlay sits next to the tracked conventions it refines.
    """
    found: dict[str, str] = {}
    cut: list[Truncated] = []

    names: list[str] = []
    for name in PROJECT_FILES:
        names.append(name)
        if (beside := companion(name)) is not None:
            names.append(beside)

    for name in names:
        path = root / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not text.strip():
            continue
        if len(text) > max_chars:
            cut.append(Truncated(name=name, kept=max_chars, total=len(text)))
            text = text[:max_chars] + "\n[... truncated ...]"
        found[name] = text

    return ProjectInstructions(files=found, truncated=tuple(cut))
