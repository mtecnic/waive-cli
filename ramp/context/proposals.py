"""Skill proposals: what a session suggested a skill should become, staged for review.

The distiller may conclude that a skill the session used should encode a correction
the person made, or that a procedure worked out here deserves a skill of its own.
Those are written to `<skills_dir>/.proposals/<name>.md` -- never applied -- with a
header naming the session and the reason, and a whole replacement body rather than a
diff: the model writes a complete skill, the loader can validate it, and `review`
renders the diff itself. The loader reads `*.md` at a directory's root and `SKILL.md`
below it, so `.proposals/` is never a skill and never in the index; a test pins that.

One pending proposal per name: a new one replaces it, which is the whole of the
consolidation SkillClaw does in the background.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from ramp.context.skills import FRONTMATTER, Skill, write_skill_file
from ramp.util.fs import atomic_write_bytes

PROPOSALS_DIR = ".proposals"


@dataclass(slots=True)
class Proposal:
    name: str
    description: str
    body: str
    action: str
    session_id: str
    created_at: str
    reason: str
    path: Path


class ProposalStore:
    def __init__(self, skills_dir: Path) -> None:
        self.skills_dir = skills_dir
        self.directory = skills_dir / PROPOSALS_DIR

    def path_for(self, name: str) -> Path:
        return self.directory / f"{name}.md"

    def stage(
        self, *, name: str, description: str, body: str, action: str, reason: str, session_id: str
    ) -> Path:
        self.directory.mkdir(parents=True, exist_ok=True)
        header = {
            "name": name,
            "description": description,
            "proposal_action": action,
            "proposal_session": session_id,
            "proposal_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "proposal_reason": reason,
        }
        text = "---\n" + yaml.safe_dump(header, sort_keys=False, allow_unicode=True) + "---\n\n" + body.strip() + "\n"
        path = self.path_for(name)
        atomic_write_bytes(path, text.encode("utf-8"))
        return path

    def list(self) -> list[Proposal]:
        if not self.directory.is_dir():
            return []
        found = [self._parse(p) for p in sorted(self.directory.glob("*.md"))]
        return [p for p in found if p is not None]

    def get(self, name: str) -> Proposal | None:
        path = self.path_for(name)
        return self._parse(path) if path.is_file() else None

    def _parse(self, path: Path) -> Proposal | None:
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return None
        match = FRONTMATTER.match(raw)
        if match is None:
            return None
        try:
            meta = yaml.safe_load(match.group(1)) or {}
        except yaml.YAMLError:
            return None
        if not isinstance(meta, dict):
            return None
        return Proposal(
            name=str(meta.get("name") or path.stem),
            description=str(meta.get("description") or ""),
            body=raw[match.end() :].strip(),
            action=str(meta.get("proposal_action") or "patch"),
            session_id=str(meta.get("proposal_session") or ""),
            created_at=str(meta.get("proposal_at") or ""),
            reason=str(meta.get("proposal_reason") or ""),
            path=path,
        )

    def rendered(self, proposal: Proposal) -> str:
        """The file `apply` would write."""
        return (
            f"---\nname: {proposal.name}\ndescription: {proposal.description}\n---\n\n"
            f"{proposal.body.strip()}\n"
        )

    def diff(self, name: str, current: Skill | None) -> str:
        proposal = self.get(name)
        if proposal is None:
            return ""
        before = ""
        if current is not None and current.path is not None:
            try:
                before = current.path.read_text(encoding="utf-8")
            except OSError:
                before = ""
        after = self.rendered(proposal)
        lines = difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"{name} (current)" if before else "/dev/null",
            tofile=f"{name} (proposed)",
        )
        return "".join(lines)

    def target_for(self, name: str) -> Path:
        """Where applying a proposal for ``name`` writes.

        A skill installed by `waive skills add` lives at `<name>/SKILL.md` beside the
        scripts and references it ships. Writing the flat `<name>.md` that
        `write_skill_file` produces left the directory untouched and added a second
        file of the same name, so the loader saw one name twice and the patch the
        reviewer approved was not the file the model would read.
        """
        directory = self.skills_dir / name / "SKILL.md"
        return directory if directory.is_file() else self.skills_dir / f"{name}.md"

    def apply(self, name: str) -> Path:
        proposal = self.get(name)
        if proposal is None:
            raise FileNotFoundError(f"no proposal named {name}")
        target = self.target_for(proposal.name)
        if target.name == "SKILL.md":
            atomic_write_bytes(target, self.rendered(proposal).encode("utf-8"))
            written = target
        else:
            written = write_skill_file(
                self.skills_dir, proposal.name, proposal.description, proposal.body
            )
        proposal.path.unlink(missing_ok=True)
        return written

    def discard(self, name: str) -> bool:
        path = self.path_for(name)
        if not path.is_file():
            return False
        path.unlink()
        return True
