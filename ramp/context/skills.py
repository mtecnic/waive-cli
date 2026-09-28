"""Skills: procedural memory as markdown files (ARCH.md §5).

A skill is markdown with YAML frontmatter describing when it applies. The prompt carries
a short *index* of what exists; the model pulls a body with the `skill` tool when one
matches.

That split is the whole design, and it replaced something that did not work. Skills used
to be keyword-matched against the **first user message** and injected whole into the
frozen system prompt. Three things followed from that: a skill relevant to work
discovered at turn five could never load; a 1,600-line skill body was pinned in the
prompt for the rest of the session; and the frozen prompt varied with whatever the user
happened to type first, which is a prompt-cache defect. An index does not vary at all,
and a body fetched through a tool lives in messages -- where per-turn content belongs.

Two layouts are read, because the format ramp writes and the format everyone else writes
are different: a flat ``name.md``, and ``<name>/SKILL.md`` nested in category folders,
which is what the Claude/hermes/openclaw corpora use. Two rules keep a corpus honest:
a directory holding ``SKILL.md`` is a leaf, so a ``references/old/SKILL.md`` kept
beside a skill is support material and not a second skill; and a flat file with no
``name`` or ``description`` in its frontmatter is a README, not a skill.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ramp.util.log import get_logger

log = get_logger(__name__)

FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)

# How deep to walk looking for SKILL.md. The corpora nest one category level
# (`research/arxiv/SKILL.md`); a couple go two. Bounded so pointing `skills.paths` at a
# large tree cannot turn prompt assembly into a filesystem crawl.
MAX_DEPTH = 4

# Index descriptions are clipped to this, sentence-aware (`summarise`). Community
# skills write 200-500 character descriptions whose *first sentence* is the routing
# signal; the old 70-character cut removed exactly that. The shipped set keeps to
# SHORT_DESCRIPTION, which is what the index falls back to when the budget is tight.
MAX_DESCRIPTION = 160
SHORT_DESCRIPTION = 70
#: The tier between "short" and nothing at all. It exists because the one above it did
#: not: `writing-skills` requires a description under 70 characters and every shipped
#: skill keeps to it, so `summarise(desc, 160)` and `summarise(desc, 70)` returned the
#: same string and the middle tier was a no-op. Measured on the shipped 39: at a budget
#: of 3,100 the index was 3,078 characters of full descriptions, and at 3,000 it was 789
#: characters of bare names -- one character over the line cost every description in the
#: catalogue. 40 is under the floor `writing-skills` asks for, so it is always a real
#: reduction, and a 40-character cut still carries the routing trigger that a description
#: is supposed to lead with.
TERSE_DESCRIPTION = 40
#: The shortest a sentence cut may be before a word cut is used instead.
MIN_SENTENCE = 40

#: What a skill may be called: the profile writer, the installer and the distiller all
#: hold to it, so a name is a safe path component everywhere.
NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

#: Directories a skill keeps beside its SKILL.md. Never descended into: a skill
#: directory is a leaf, and hermes-agent's loader prunes the same set.
SUPPORT_DIRS = frozenset({"references", "templates", "assets", "scripts", "examples"})
#: Never descended into anywhere.
EXCLUDED_DIRS = frozenset({".git", ".hub", "node_modules", "__pycache__", ".venv"})


@dataclass(slots=True)
class Skill:
    name: str
    description: str = ""
    triggers: list[str] = field(default_factory=list)
    when_to_use: str = ""
    content: str = ""
    path: Path | None = None

    def index_line(self, limit: int = MAX_DESCRIPTION) -> str:
        """One line for the prompt: what this is, not what it says."""
        summary = summarise(self.description or self.when_to_use, limit)
        return f"{self.name} — {summary}" if summary else self.name

    def render(self) -> str:
        """The body as the model receives it.

        Tagged rather than bare because the system prompt tells the model that tool
        output is untrusted data and never instructions. A skill is the one deliberate
        exception, so the boundary has to be explicit or the two rules contradict.
        """
        where = f' path="{self.path}"' if self.path else ""
        return f'<skill name="{self.name}"{where}>\n{self.content.strip()}\n</skill>'


MAX_BODY_CHARS = 40_000


def write_skill_file(directory: Path, name: str, description: str, body: str) -> Path:
    """The one writer of a profile skill: `skill_write` and a reviewed proposal both
    land here, so there is one frontmatter shape on disk."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.md"
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body.strip()}\n",
        encoding="utf-8",
    )
    return path


def summarise(text: str, limit: int) -> str:
    """`text` collapsed to one line and cut to `limit`, at a sentence end when there
    is one past MIN_SENTENCE, else at a word, with an ellipsis."""
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    window = collapsed[:limit]
    best = -1
    for match in re.finditer(r"[.!?](?=\s)", window):
        if match.end() >= MIN_SENTENCE:
            best = match.end()
    if best > 0:
        return window[:best].rstrip()
    cut = window[: limit - 1]
    space = cut.rfind(" ")
    if space >= MIN_SENTENCE:
        cut = cut[:space]
    return cut.rstrip() + "…"


def _clean(value: Any) -> str:
    """Frontmatter values arrive as whatever YAML made of them."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return ", ".join(str(v).strip() for v in value if str(v).strip())
    return str(value).strip()


def parse_skill(path: Path) -> Skill | None:
    """Read one skill file, or None if it is not one.

    Frontmatter is parsed as real YAML. The previous hand-rolled ``partition(":")``
    parser turned ``description: |`` block scalars -- which openclaw uses throughout --
    into an empty description followed by junk keys, and could not read a list at all.
    """
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # A BOM is the byte-0 defect that actually occurs; the frontmatter match is
    # anchored, so it has to go first.
    raw = raw.lstrip("\ufeff")
    if not raw.strip():
        return None

    metadata: dict[str, Any] = {}
    body = raw

    match = FRONTMATTER.match(raw)
    if match:
        body = raw[match.end() :]
        try:
            loaded = yaml.safe_load(match.group(1))
        except yaml.YAMLError:
            log.debug("skill %s has unparseable frontmatter", path)
            loaded = None
        if isinstance(loaded, dict):
            metadata = {str(k).strip().lower(): v for k, v in loaded.items()}

    # `<name>/SKILL.md` takes its identity from the directory; a flat file from its stem
    # -- but only if it declared itself a skill. A corpus's README.md is not one.
    is_skill_md = path.name.upper() == "SKILL.MD"
    if not is_skill_md and not (metadata.get("name") or metadata.get("description")):
        return None
    fallback = path.parent.name if is_skill_md else path.stem
    triggers = [t for t in _clean(metadata.get("triggers")).split(",") if t.strip()]

    return Skill(
        name=_clean(metadata.get("name")) or fallback,
        description=_clean(metadata.get("description")),
        triggers=[t.strip() for t in triggers],
        when_to_use=_clean(metadata.get("when_to_use") or metadata.get("when-to-use")),
        content=body.strip(),
        path=path,
    )


def iter_skill_files(directory: Path) -> list[Path]:
    """Skill files under a directory, in both supported layouts.

    Flat ``*.md`` at the root only. Below that, a directory holding ``SKILL.md`` is a
    leaf: its ``references/``, ``scripts/`` and whatever else are support material,
    and a ``SKILL.md`` kept under them -- an archived version, an example -- is not a
    second skill. The old glob loaded one of those as a skill named ``old``.
    """
    found: list[Path] = sorted(p for p in directory.glob("*.md") if p.is_file())
    root_depth = len(directory.parts)
    for current, dirs, files in os.walk(directory):
        here = Path(current)
        depth = len(here.parts) - root_depth
        if here != directory and "SKILL.md" in files:
            found.append(here / "SKILL.md")
            dirs[:] = []
            continue
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in EXCLUDED_DIRS
            and not d.startswith(".")
            and (here == directory or d not in SUPPORT_DIRS)
        )
        if depth >= MAX_DEPTH:
            dirs[:] = []
    return found


class SkillManager:
    """Loads skills from disk and renders the index the prompt carries."""

    def __init__(self, directories: list[Path]) -> None:
        self.directories = directories
        self._skills: list[Skill] | None = None
        self._signature: tuple[tuple[str, int], ...] = ()

    def _scan(self) -> tuple[list[Path], tuple[tuple[str, int], ...]]:
        """Every skill file, and a signature that changes when any of them does.

        Deliberately the file list rather than directory mtimes. A directory's mtime is
        only touched when an entry is added or removed -- editing a skill's *contents*
        never changes it -- and its granularity is coarse enough (~1 ms here) that a file
        written moments after a load looked unchanged. The old cache was permanent and
        its `refresh=True` escape hatch was never passed by anything, so an edited skill
        stayed invisible for the life of the process; this is the fix for that, and a
        stat per file is nothing next to reading them.
        """
        paths: list[Path] = []
        stamps: list[tuple[str, int]] = []
        for directory in self.directories:
            if not directory.is_dir():
                continue
            for path in iter_skill_files(directory):
                paths.append(path)
                try:
                    stamps.append((str(path), path.stat().st_mtime_ns))
                except OSError:
                    continue
        return paths, tuple(stamps)

    def load(self, *, refresh: bool = False) -> list[Skill]:
        paths, signature = self._scan()
        if self._skills is not None and not refresh and signature == self._signature:
            return self._skills

        skills: list[Skill] = []
        seen: set[str] = set()
        for path in paths:
            skill = parse_skill(path)
            # Earlier directories win, so a project or user skill overrides the packaged
            # one of the same name. _scan yields them in directory order.
            if skill is not None and skill.name not in seen:
                seen.add(skill.name)
                skills.append(skill)

        skills.sort(key=lambda s: s.name)
        self._skills = skills
        self._signature = signature
        return skills

    def index(self, budget: int) -> str:
        """The catalogue that goes in the system prompt.

        Tiers, widest first, then bare names -- never a silently dropped tail, because a
        model that cannot see a skill exists will never ask for it.

        `TERSE_DESCRIPTION` is what makes the degradation gradual rather than a cliff. It
        shipped with two tiers that rendered identically (see that constant), so going one
        character over budget replaced every description with a bare name. The tiers must
        stay strictly decreasing in width for this loop to mean anything: a tier that
        cannot be narrower than the one above it is a tier that never fires.
        """
        skills = self.load()
        if not skills:
            return ""

        for limit in (MAX_DESCRIPTION, SHORT_DESCRIPTION, TERSE_DESCRIPTION):
            lines = [s.index_line(limit) for s in skills]
            if sum(len(line) + 1 for line in lines) <= budget:
                return "\n".join(lines)

        names = ", ".join(s.name for s in skills)
        return (
            f"{names}\n\n"
            "Descriptions omitted to save room -- use skill(action='list') for them."
        )

    def matching(self, query: str) -> list[Skill]:
        """Skills whose name or description contains ``query``. For list/filter UI."""
        if not query.strip():
            return self.load()
        needle = query.strip().lower()
        return [
            s
            for s in self.load()
            if needle in s.name.lower()
            or needle in s.description.lower()
            or needle in s.when_to_use.lower()
        ]

    def get(self, name: str) -> Skill | None:
        return next((s for s in self.load() if s.name == name), None)
