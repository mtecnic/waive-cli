"""Context builder, memory, skills and workspace tests.

The freezing tests are the point: the prompt must be byte-identical across turns, or
prompt caching is defeated on every request. The prior implementation had a cache
keyed on the user's query, so it rebuilt the prompt every turn -- the exact inverse of
the design principle it claimed to implement.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.context.builder import ContextBuilder
from ramp.context.memory import MemoryStore
from ramp.context.prompt import format_section
from ramp.context.skills import SkillManager, extract_terms, parse_skill
from ramp.context.workspace import snapshot


class TestPromptFreezing:
    async def test_prompt_is_byte_identical_across_turns(self, workspace: Path) -> None:
        builder = ContextBuilder(workdir=workspace)

        first = await builder.build("add a feature")
        second = await builder.build("something completely different")

        assert first == second, "the system prompt must not change between turns"
        assert builder.is_frozen

    async def test_workspace_changes_do_not_alter_a_frozen_prompt(
        self, workspace: Path
    ) -> None:
        builder = ContextBuilder(workdir=workspace)
        first = await builder.build("task")

        (workspace / "brand_new_file.py").write_text("x = 1\n", encoding="utf-8")

        assert await builder.build("task") == first

    async def test_invalidate_allows_an_explicit_rebuild(self, workspace: Path) -> None:
        builder = ContextBuilder(workdir=workspace)
        await builder.build("task")
        builder.invalidate()

        assert not builder.is_frozen
        assert await builder.build("task")

    async def test_parts_are_inspectable(self, workspace: Path) -> None:
        builder = ContextBuilder(workdir=workspace)
        await builder.build("task")

        assert builder.parts is not None
        assert builder.parts.sizes()["base"] > 1000, "the base prompt is a real artifact"


class TestPromptContent:
    async def test_contains_the_non_negotiable_rules(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")

        assert "Read a file before you edit it" in prompt
        assert "Never invent file contents" in prompt
        assert "Do not report success you have not verified" in prompt

    async def test_includes_the_workspace_root(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert str(workspace) in prompt

    async def test_has_no_timestamp(self, workspace: Path) -> None:
        """A clock in the prompt changes it every conversation and invites bad reasoning."""
        import re

        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert not re.search(r"\d{4}-\d{2}-\d{2}", prompt)

    def test_format_section_wraps_and_skips_empties(self) -> None:
        assert format_section("memory", "content") == "<memory>\ncontent\n</memory>"
        assert format_section("memory", "   ") == ""


class TestProjectInstructions:
    async def test_agents_md_is_picked_up(self, workspace: Path) -> None:
        (workspace / "AGENTS.md").write_text("Always use tabs.\n", encoding="utf-8")
        prompt = await ContextBuilder(workdir=workspace).build("task")

        assert "Always use tabs." in prompt
        assert "<project-instructions>" in prompt

    async def test_several_instruction_files_are_combined(self, workspace: Path) -> None:
        (workspace / "AGENTS.md").write_text("rule one\n", encoding="utf-8")
        (workspace / "CLAUDE.md").write_text("rule two\n", encoding="utf-8")
        prompt = await ContextBuilder(workdir=workspace).build("task")

        assert "rule one" in prompt
        assert "rule two" in prompt

    async def test_absent_files_add_no_section(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert "<project-instructions>" not in prompt


class TestMemory:
    def test_append_and_read(self, tmp_path: Path) -> None:
        store = MemoryStore(directory=tmp_path / "memory")
        store.append("user", "prefers concise answers")

        assert "prefers concise answers" in store.read("user")

    def test_duplicate_entries_are_not_repeated(self, tmp_path: Path) -> None:
        store = MemoryStore(directory=tmp_path / "memory")
        store.append("user", "same fact")
        store.append("user", "same fact")

        assert store.read("user").count("same fact") == 1

    def test_remove(self, tmp_path: Path) -> None:
        store = MemoryStore(directory=tmp_path / "memory")
        store.append("user", "keep this")
        store.append("user", "drop this")

        assert store.remove("user", "drop this")
        assert "keep this" in store.read("user")
        assert "drop this" not in store.read("user")

    def test_render_respects_the_budget(self, tmp_path: Path) -> None:
        store = MemoryStore(directory=tmp_path / "memory", budget=100)
        store.write("user", "x" * 500)

        rendered = store.render()
        assert len(rendered) < 200
        assert "truncated" in rendered

    def test_missing_directory_is_empty_not_an_error(self, tmp_path: Path) -> None:
        assert MemoryStore(directory=tmp_path / "nope").render() == ""

    async def test_memory_reaches_the_prompt(self, workspace: Path, tmp_path: Path) -> None:
        store = MemoryStore(directory=tmp_path / "memory")
        store.append("user", "always run ruff before committing")

        prompt = await ContextBuilder(workdir=workspace, memory=store).build("task")
        assert "always run ruff before committing" in prompt


class TestSkills:
    def _write(self, directory: Path, name: str, triggers: str, body: str) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{name}.md").write_text(
            f"---\nname: {name}\ndescription: about {name}\ntriggers: {triggers}\n---\n{body}\n",
            encoding="utf-8",
        )

    def test_frontmatter_is_parsed(self, tmp_path: Path) -> None:
        self._write(tmp_path, "testing", "pytest, fixtures", "Use pytest fixtures.")
        skill = parse_skill(tmp_path / "testing.md")

        assert skill is not None
        assert skill.name == "testing"
        assert skill.triggers == ["pytest", "fixtures"]
        assert "Use pytest fixtures." in skill.content

    def test_file_without_frontmatter_still_loads(self, tmp_path: Path) -> None:
        (tmp_path / "plain.md").write_text("just content\n", encoding="utf-8")
        skill = parse_skill(tmp_path / "plain.md")

        assert skill is not None
        assert skill.name == "plain"

    def test_relevant_skill_is_selected(self, tmp_path: Path) -> None:
        self._write(tmp_path, "testing", "pytest, fixtures", "body")
        self._write(tmp_path, "docker", "container, dockerfile", "body")

        selected = SkillManager([tmp_path]).select("write pytest fixtures for this module")
        assert [s.name for s in selected] == ["testing"]

    def test_irrelevant_task_selects_nothing(self, tmp_path: Path) -> None:
        self._write(tmp_path, "docker", "container, dockerfile", "body")
        assert SkillManager([tmp_path]).select("rename a css class") == []

    def test_selection_is_capped(self, tmp_path: Path) -> None:
        for index in range(10):
            self._write(tmp_path, f"skill{index}", "pytest", "body")
        assert len(SkillManager([tmp_path]).select("pytest")) <= 3

    def test_earlier_directory_wins(self, tmp_path: Path) -> None:
        project_dir, global_dir = tmp_path / "project", tmp_path / "global"
        self._write(project_dir, "testing", "pytest", "PROJECT VERSION")
        self._write(global_dir, "testing", "pytest", "GLOBAL VERSION")

        skill = SkillManager([project_dir, global_dir]).get("testing")
        assert skill is not None
        assert "PROJECT VERSION" in skill.content

    @pytest.mark.parametrize("word", ["this", "that", "file", "help"])
    def test_stopwords_are_excluded(self, word: str) -> None:
        assert word not in extract_terms(f"{word} something")

    def test_short_words_are_excluded(self) -> None:
        assert extract_terms("a an the go") == set()

    async def test_selected_skill_reaches_the_prompt(
        self, workspace: Path, tmp_path: Path
    ) -> None:
        self._write(tmp_path, "testing", "pytest", "SKILL BODY HERE")
        builder = ContextBuilder(workdir=workspace, skills=SkillManager([tmp_path]))

        prompt = await builder.build("add pytest coverage")
        assert "SKILL BODY HERE" in prompt


class TestWorkspaceSnapshot:
    async def test_reports_a_non_git_directory(self, workspace: Path) -> None:
        result = await snapshot(workspace)
        assert not result.is_git_repo
        assert "Not a git repository" in result.render()

    async def test_lists_the_top_level_layout(self, workspace: Path) -> None:
        (workspace / "src").mkdir()
        (workspace / "README.md").write_text("x", encoding="utf-8")

        rendered = (await snapshot(workspace)).render()
        assert "src/" in rendered
        assert "README.md" in rendered

    async def test_noise_directories_are_hidden(self, workspace: Path) -> None:
        (workspace / "node_modules").mkdir()
        (workspace / "__pycache__").mkdir()
        (workspace / "src").mkdir()

        rendered = (await snapshot(workspace)).render()
        assert "node_modules" not in rendered
        assert "__pycache__" not in rendered
        assert "src/" in rendered

    async def test_detects_a_git_repo_and_its_changes(self, workspace: Path) -> None:
        import subprocess

        subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=workspace, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=workspace, check=True)
        (workspace / "a.py").write_text("x = 1\n", encoding="utf-8")

        result = await snapshot(workspace)
        assert result.is_git_repo
        assert any("a.py" in entry for entry in result.changed_files)
