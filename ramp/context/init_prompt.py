"""Generating a project instruction file.

ramp reads five conventions files -- see `project.PROJECT_FILES` -- and until now had no
way to write one. This builds the prompt that does it.

**There is no engine and no tool here.** `/init` assembles a string and submits it as an
ordinary user turn, so the agent does the work with the tools it already has. That keeps
the system prompt untouched, so prompt caching survives, and it works identically against
any backend. hermes arrived at the same shape for its own `/init`, and it is the right
one: a dedicated tool would reimplement `read_file` and `search_files` badly.

The one thing worth doing harness-side is reading an existing file and **inlining it**.
opencode's prompt says "improve it in place" and never reads the file, which leaves the
model to notice and go looking -- and when it does not, it regenerates from scratch and
silently discards whatever the user had written.
"""

from __future__ import annotations

from pathlib import Path

from ramp.context.project import PROJECT_FILES

# The default when a repository has nothing. AGENTS.md rather than RAMP.md because a
# repo should not need one instruction file per tool -- the same argument project.py
# makes for reading all five.
DEFAULT_FILE = "AGENTS.md"

# Read back before generating an update. Larger than project.py's own limit would be
# pointless: anything beyond that is truncated out of the prompt anyway.
MAX_EXISTING_CHARS = 12_000


QUALITY_BAR = """\
Every line has to answer one question: **would an agent likely get this wrong without \
being told?** If not, leave it out.

- **Short.** Under 100 lines. This file is loaded into every session and costs context \
on every turn, so a line that earns nothing is a line that costs something forever.
- **Exact commands only, and only ones you verified.** `uv run pytest tests/ -q`, never \
"run the tests". Take them from the manifest, the Makefile, the CI config or the \
existing docs. Never write a command you did not see evidence for.
- **No generic advice.** "Write tests for new code" and "follow best practices" are \
banned. If a line would be true of any repository, cut it.
- **Conventions you observed, not ones you assume.** Naming, module layout, error \
handling, commit style -- only what the code actually shows.
- **Pitfalls that would cost someone an hour**: required environment variables, \
generated files not to hand-edit, a slow or flaky suite, a port already in use. Skip \
the section entirely if you did not find any.
- **No file-by-file tour**, no directory listing, no standard language conventions, and \
no invented sections like "Common Development Tasks" or "Tips for Development".

Structure it flat and scannable: a one-paragraph overview, then a few focused sections.\
"""


def target(root: Path) -> tuple[Path, str | None]:
    """Where to write, and the name of what is already there.

    The first of the files ramp reads that exists is the one to update -- writing a
    second file that disagrees with the first is worse than not writing one at all,
    because ramp would then feed the model both.
    """
    for name in PROJECT_FILES:
        if (root / name).is_file():
            return root / name, name
    return root / DEFAULT_FILE, None


def _read(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if len(text) > MAX_EXISTING_CHARS:
        text = text[:MAX_EXISTING_CHARS] + "\n[... truncated ...]"
    return text


def build(root: Path, notes: str = "") -> str:
    """The prompt that produces a project instruction file for ``root``."""
    path, existing_name = target(root)

    lines = [
        f"Write a project instruction file for the repository at {root}.",
        "",
        f"It will be saved as {path.name}. Waive loads it as project context at the "
        "start of every session, so it should teach an agent how to work in THIS "
        "repository: what it is, the exact build and test commands, the conventions the "
        "code actually follows, and the traps that waste an afternoon.",
        "",
        "Investigate before writing. Read the manifests and toolchain files first "
        "(pyproject.toml, package.json, Cargo.toml, go.mod, Makefile, CI workflows, "
        "lockfiles), then the layout, the README, and the test and lint configuration. "
        "Learn the real commands rather than guessing them.",
        "",
        QUALITY_BAR,
    ]

    if existing_name is not None:
        lines += [
            "",
            f"**{existing_name} already exists, and its current content is below.** Do "
            "not regenerate it from scratch. Keep the author's wording, their sections "
            "and their rules; change only what is missing or verifiably stale -- a "
            "command that no longer exists, a path that moved. Prefer small surgical "
            "edits to a rewrite.",
            "",
            f"<<<EXISTING_{existing_name.upper().replace('.', '_').replace('/', '_')}",
            _read(path).strip(),
            f"EXISTING_{existing_name.upper().replace('.', '_').replace('/', '_')}",
        ]

    if notes.strip():
        lines += [
            "",
            "The user added these instructions. They override the guidance above where "
            f"they conflict:\n{notes.strip()}",
        ]

    lines += [
        "",
        "Print the complete file in a single fenced ```markdown block and nothing else "
        "after it. **Do not write it to disk** -- the user reviews it first and waive "
        "saves it.",
    ]
    return "\n".join(lines)


def extract(text: str) -> str:
    """The fenced block from a drafted reply, or "".

    ramp does the writing rather than the model, so the confirmation step is real. That
    means pulling the file back out of the draft, and taking the *last* fenced block:
    a reply that shows a command before the file would otherwise hand back the command.
    """
    fence = "```"
    blocks: list[str] = []
    lines = text.splitlines()
    inside: list[str] | None = None

    for line in lines:
        if line.lstrip().startswith(fence):
            if inside is None:
                inside = []
            else:
                blocks.append("\n".join(inside))
                inside = None
            continue
        if inside is not None:
            inside.append(line)

    if not blocks:
        return ""
    return blocks[-1].strip() + "\n"
