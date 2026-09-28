"""The shipped skill set, and the corpora on this machine.

Two jobs. First, guard the skills ramp ships: a skill is instructions the model is told
to follow, so one naming a tool ramp does not have is worse than no skill at all -- it
produces a failed call and a confused turn. Second, prove the loader actually reads the
layouts other agents write, since that was the whole reason it read nothing before.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ramp.cli.runtime import DEFAULT_SKILL_PATHS, PACKAGED_SKILLS
from ramp.context.skills import (
    MAX_DESCRIPTION,
    SHORT_DESCRIPTION,
    TERSE_DESCRIPTION,
    SkillManager,
    parse_skill,
)

# Tools ramp does not have. A shipped skill telling the model to call one of these is a
# porting mistake -- the corpora were written for agents with a different tool surface.
#
# `web_search` and `web_fetch` used to be on this list and are not any more: they became
# real builtins. Keep this in step with ramp/tool/builtin/ or the guard starts lying in
# whichever direction is more annoying.
FOREIGN_TOOLS = re.compile(
    r"\b(web_extract|browser_\w+|delegate_task|skill_view|skills_list"
    r"|execute_code|image_generate|video_generate|vision_analyze|computer_use|kanban_\w+)\b"
)

# Both layouts, because skills that carry scripts ship as a directory. Globbing only
# top-level *.md silently skipped every one of those -- including the ones most likely
# to reference a file that is not there.
SHIPPED = [s.path for s in SkillManager([PACKAGED_SKILLS]).load() if s.path]

# Support files that ship alongside a skill, so a step naming one is not a lie.
BUNDLED = sorted(
    p
    for p in PACKAGED_SKILLS.rglob("*")
    if p.is_file() and p.name != "SKILL.md" and p.suffix != ".md"
)


class TestTheShippedSet:
    def test_some_skills_ship(self) -> None:
        """They used to sit in the repo root, off the load path and out of the wheel."""
        assert SHIPPED, f"no skills found in {PACKAGED_SKILLS}"

    def test_the_packaged_directory_is_inside_the_package(self) -> None:
        """`packages = ["ramp"]` is what puts them in the wheel. Outside it they ship
        to nobody."""
        assert PACKAGED_SKILLS.name == "skills"
        assert PACKAGED_SKILLS.parent.name == "ramp"

    @pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.parent.name)
    def test_every_shipped_skill_parses(self, path: Path) -> None:
        skill = parse_skill(path)
        expected = path.parent.name if path.name == "SKILL.md" else path.stem
        assert skill is not None
        assert skill.name == expected, "name must match the file or directory"
        assert skill.description, "a skill with no description is invisible in the index"
        assert skill.content.strip(), "empty body"

    @pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.parent.name)
    def test_descriptions_fit_the_index(self, path: Path) -> None:
        skill = parse_skill(path)
        assert skill is not None
        assert len(skill.description) <= SHORT_DESCRIPTION, (
            f"{skill.description!r} is {len(skill.description)} chars; the shipped set "
            f"keeps to {SHORT_DESCRIPTION} so the index stays in its full tier with room "
            "for the user's own"
        )

    @pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.parent.name)
    def test_no_shipped_skill_names_a_tool_ramp_lacks(self, path: Path) -> None:
        """The guard against a bad port. These files came from agents whose tool surface
        is not ours; an unfixed reference tells the model to call something absent."""
        offenders = sorted(set(FOREIGN_TOOLS.findall(path.read_text(encoding="utf-8"))))
        assert not offenders, f"{path.name} references {offenders}"

    @pytest.mark.parametrize("path", SHIPPED, ids=lambda p: p.parent.name)
    def test_referenced_support_files_exist(self, path: Path) -> None:
        """A step that says `python scripts/foo.py` when scripts/foo.py is not shipped
        is worse than no step: the model runs it and gets a confusing failure."""
        body = path.read_text(encoding="utf-8")
        for match in re.finditer(r"(?<![\w/])(scripts|references|templates|assets)/([\w.-]+)", body):
            referenced = path.parent / match.group(0)
            # `scripts/run_tests.sh` in a debugging skill means the *user's* repo script,
            # not ours -- only enforce it when the skill ships that directory at all.
            if (path.parent / match.group(1)).is_dir():
                assert referenced.exists(), f"{path.parent.name} references missing {match.group(0)}"

    def test_no_bundled_file_carries_a_credential(self) -> None:
        """One skill in the corpora on this machine ships a plaintext admin password in
        its frontmatter. Nothing like that goes in the wheel."""
        # A *quoted literal* assigned to a secret-shaped name. Without the quotes this
        # fires on `token = _token_from_url(line)` and on a claimToken= in an example
        # URL, which is how a guard like this gets switched off for being noisy.
        pattern = re.compile(
            r"\b(password|passwd|secret|api_key|apikey|token)\s*[:=]\s*"
            r"[\"'][A-Za-z0-9!@#$%^&*_-]{8,}[\"']",
            re.I,
        )
        placeholders = ("YOUR", "EXAMPLE", "XXX", "CHANGEME", "REPLACE", "<")
        offenders = []
        for path in [*SHIPPED, *BUNDLED]:
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for line in text.splitlines():
                if pattern.search(line) and not any(p in line.upper() for p in placeholders):
                    offenders.append(f"{path.name}: {line.strip()[:70]}")
        assert not offenders, "possible credential in a shipped file:\n" + "\n".join(offenders[:5])

    def test_the_shipped_set_leaves_room_for_the_users_own(self) -> None:
        """Past the budget the index degrades to bare names, which loses the routing
        signal. Testing the shipped set alone is not enough -- it is never alone. A live
        run with the packaged set plus one user corpus came to 3.1 KB and silently fell
        back to names under the original 2500-char default.
        """
        from ramp.config.schema import SkillConfig

        budget = SkillConfig().index_budget
        shipped = SkillManager([PACKAGED_SKILLS]).load()
        used = sum(len(s.index_line()) + 1 for s in shipped)
        headroom = budget - used
        assert headroom > 800, (
            f"{len(shipped)} shipped skills use {used} of {budget} chars, leaving "
            f"{headroom} for the user's own -- about {headroom // 78} skills"
        )


class TestTheGuardIsInStep:
    def test_the_foreign_list_names_no_tool_that_actually_exists(self) -> None:
        """A stale entry here fails a shipped skill for naming a tool ramp has. That
        happened the moment web_search became a builtin."""
        from ramp.tool.registry import default_registry

        real = {t.name for t in default_registry().all_tools}
        listed = set(re.findall(r"[a-z_]+(?=\\w\*|\|)", FOREIGN_TOOLS.pattern))
        overlap = {name for name in real if f"|{name}|" in f"|{FOREIGN_TOOLS.pattern}|"}
        assert not (real & listed), f"{real & listed} are real tools"
        assert not overlap, f"{overlap} are real tools"


class TestRealCorpora:
    """The layouts that made the old loader read nothing: `<name>/SKILL.md` nested in
    category folders, and `description: |` block scalars. Covered hermetically in
    test_context.py; these run against the real thing when it is present."""

    @pytest.mark.parametrize("directory", DEFAULT_SKILL_PATHS, ids=lambda p: p.name)
    def test_a_present_corpus_loads_with_descriptions(self, directory: Path) -> None:
        if not directory.is_dir():
            pytest.skip(f"{directory} is not installed on this machine")

        skills = SkillManager([directory]).load()
        assert skills, f"{directory} has skills on disk but none loaded"

        described = [s for s in skills if s.description]
        assert len(described) >= len(skills) - 1, (
            "most skills should have a parsed description; a bare frontmatter parser "
            "silently drops block scalars"
        )

    def test_the_default_paths_are_other_agents_directories(self) -> None:
        """Read in place rather than copied. A copy is a fork that goes stale."""
        names = {p.parent.name for p in DEFAULT_SKILL_PATHS}
        assert {".claude", ".agents", ".openclaw"} <= names


class TestGoingOverBudgetIsAStepNotACliff:
    """The index degraded from full descriptions straight to bare names.

    `writing-skills` requires a description under 70 characters and every shipped skill
    keeps to it, so `summarise(desc, 160)` and `summarise(desc, 70)` returned the same
    string: the middle tier was a no-op. Measured on the shipped set, a budget of 3,100
    gave 3,078 characters of descriptions and 3,000 gave 789 characters of bare names --
    one character over the line cost every description in the catalogue, which is the
    opposite of graceful.
    """

    @staticmethod
    def _manager() -> SkillManager:
        return SkillManager([PACKAGED_SKILLS])

    def test_the_tiers_are_strictly_narrower_each_time(self) -> None:
        """A tier that cannot be narrower than the one above it never fires."""
        assert MAX_DESCRIPTION > SHORT_DESCRIPTION > TERSE_DESCRIPTION

    def test_the_terse_tier_is_under_what_the_shipped_set_uses(self) -> None:
        """The reason the old middle tier did nothing: it was above every description.

        `test_descriptions_fit_the_index` holds the shipped set at or under
        SHORT_DESCRIPTION, so a tier at that width can only ever be a no-op.
        """
        assert TERSE_DESCRIPTION < SHORT_DESCRIPTION

    def test_one_char_over_budget_keeps_the_descriptions(self) -> None:
        manager = self._manager()
        full = manager.index(100_000)
        assert " — " in full

        squeezed = manager.index(len(full) - 1)

        assert "Descriptions omitted" not in squeezed, (
            "going one character over dropped every description"
        )
        assert " — " in squeezed
        assert len(squeezed) < len(full)

    def test_the_terse_tier_keeps_more_than_half_the_index(self) -> None:
        """Measured: 2,347 characters instead of 789. The point of the tier."""
        manager = self._manager()
        full = manager.index(100_000)
        skills = manager.load()

        terse = manager.index(len(full) - 1)
        names = len(", ".join(s.name for s in skills))

        assert len(terse) > 2 * names

    def test_a_budget_below_every_tier_still_names_every_skill(self) -> None:
        """Never a silently dropped tail: a skill the model cannot see is never asked for."""
        manager = self._manager()

        bare = manager.index(50)

        assert "Descriptions omitted" in bare
        for skill in manager.load():
            assert skill.name in bare
