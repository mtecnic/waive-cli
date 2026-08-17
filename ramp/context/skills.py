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
which is what the Claude/hermes/openclaw corpora use.
"""

from __future__ import annotations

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

# Index descriptions are clipped to this. The corpora already write descriptions to
# roughly this length because their own listings truncate; ours is the same bargain.
MAX_DESCRIPTION = 70


@dataclass(slots=True)
class Skill:
    name: str
    description: str = ""
    triggers: list[str] = field(default_factory=list)
    when_to_use: str = ""
    content: str = ""
    path: Path | None = None

    def index_line(self) -> str:
        """One line for the prompt: what this is, not what it says."""
        summary = self.description or self.when_to_use
        summary = " ".join(summary.split())
        if len(summary) > MAX_DESCRIPTION:
            summary = summary[: MAX_DESCRIPTION - 1].rstrip() + "…"
        return f"{self.name} — {summary}" if summary else self.name

    def render(self) -> str:
        """The body as the model receives it.

        Tagged rather than bare because the system prompt tells the model that tool
        output is untrusted data and never instructions. A skill is the one deliberate
        exception, so the boundary has to be explicit or the two rules contradict.
        """
        where = f' path="{self.path}"' if self.path else ""
        return f'<skill name="{self.name}"{where}>\n{self.content.strip()}\n</skill>'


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

    # `<name>/SKILL.md` takes its identity from the directory; a flat file from its stem.
    fallback = path.parent.name if path.name.upper() == "SKILL.MD" else path.stem
    triggers = [t for t in _clean(metadata.get("triggers")).split(",") if t.strip()]

    return Skill(
        name=_clean(metadata.get("name")) or fallback,
        description=_clean(metadata.get("description")),
        triggers=[t.strip() for t in triggers],
        when_to_use=_clean(metadata.get("when_to_use") or metadata.get("when-to-use")),
        content=body.strip(),
        path=path,
    )


def _find_skill_files(directory: Path) -> list[Path]:
    """Skill files under a directory, in both supported layouts."""
    found: list[Path] = list(directory.glob("*.md"))
    for depth in range(1, MAX_DEPTH + 1):
        found.extend(directory.glob("/".join(["*"] * depth) + "/SKILL.md"))
    return sorted(found)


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
            for path in _find_skill_files(directory):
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

        Over budget it degrades to bare names rather than silently dropping the tail:
        a model that cannot see a skill exists will never ask for it.
        """
        skills = self.load()
        if not skills:
            return ""

        lines = [s.index_line() for s in skills]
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
