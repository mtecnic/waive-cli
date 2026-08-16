"""Skills: procedural memory as markdown files (ARCH.md §5).

A skill is a markdown file with YAML-ish frontmatter describing when it applies.
Skills are matched against the current task and only the relevant ones are injected,
so a large library costs nothing until it is needed.

Deliberately simple matching. A local model's context is better spent on the task than
on five skills that were retrieved because they shared a common word.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

MAX_SKILLS = 3
MIN_TERM_LENGTH = 4
FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)

# Words too common to carry signal when matching a task to a skill.
STOPWORDS = frozenset(
    {
        "this", "that", "with", "from", "have", "will", "your", "what", "when",
        "which", "there", "their", "would", "could", "should", "about", "into",
        "then", "than", "them", "some", "make", "made", "does", "using", "used",
        "file", "files", "code", "please", "help", "need", "want", "like",
    }
)


@dataclass(slots=True)
class Skill:
    name: str
    description: str = ""
    triggers: list[str] = field(default_factory=list)
    content: str = ""
    path: Path | None = None

    def score(self, terms: set[str]) -> int:
        """How strongly this skill matches the given task terms."""
        score = 0
        for trigger in self.triggers:
            trigger = trigger.lower().strip()
            if not trigger:
                continue
            # A multi-word trigger matching is a much stronger signal.
            if " " in trigger:
                if all(word in terms for word in trigger.split()):
                    score += 5
            elif trigger in terms:
                score += 3

        haystack = f"{self.name} {self.description}".lower()
        score += sum(1 for term in terms if term in haystack)
        return score

    def render(self) -> str:
        return f"## {self.name}\n{self.content.strip()}"


def parse_skill(path: Path) -> Skill | None:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if not raw.strip():
        return None

    metadata: dict[str, str] = {}
    body = raw

    match = FRONTMATTER.match(raw)
    if match:
        body = raw[match.end() :]
        for line in match.group(1).splitlines():
            key, sep, value = line.partition(":")
            if sep:
                metadata[key.strip().lower()] = value.strip().strip("\"'")

    triggers = [
        t.strip()
        for t in metadata.get("triggers", "").strip("[]").split(",")
        if t.strip()
    ]

    return Skill(
        name=metadata.get("name") or path.stem,
        description=metadata.get("description", ""),
        triggers=triggers,
        content=body.strip(),
        path=path,
    )


class SkillManager:
    """Loads skills from disk and selects the ones relevant to a task."""

    def __init__(self, directories: list[Path]) -> None:
        self.directories = directories
        self._skills: list[Skill] | None = None

    def load(self, *, refresh: bool = False) -> list[Skill]:
        if self._skills is not None and not refresh:
            return self._skills

        skills: list[Skill] = []
        seen: set[str] = set()
        for directory in self.directories:
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.md")):
                skill = parse_skill(path)
                # Earlier directories win, so a project skill overrides a global one.
                if skill is not None and skill.name not in seen:
                    seen.add(skill.name)
                    skills.append(skill)

        self._skills = skills
        return skills

    def select(self, task: str, limit: int = MAX_SKILLS) -> list[Skill]:
        """The skills worth injecting for this task, best first."""
        terms = extract_terms(task)
        if not terms:
            return []

        scored = [(skill.score(terms), skill) for skill in self.load()]
        relevant = [(score, skill) for score, skill in scored if score >= 3]
        relevant.sort(key=lambda pair: -pair[0])
        return [skill for _, skill in relevant[:limit]]

    def get(self, name: str) -> Skill | None:
        return next((s for s in self.load() if s.name == name), None)


def extract_terms(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9_]+", text.lower())
    return {w for w in words if len(w) >= MIN_TERM_LENGTH and w not in STOPWORDS}
