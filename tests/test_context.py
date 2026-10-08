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
from ramp.context.skills import MAX_DESCRIPTION, SHORT_DESCRIPTION, SkillManager, parse_skill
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

    def test_hidden_names_what_the_model_never_sees(self, tmp_path: Path) -> None:
        """Truncation keeps the top of the rendering, so a later scope can vanish whole
        while an earlier one is cut mid-entry; the CLI must be able to say which."""
        store = MemoryStore(directory=tmp_path / "memory", budget=60)
        store.write("project", "p" * 70)  # "[project]\n" + 70 = 80 chars, cut after 60
        store.write("user", "u" * 20)

        hidden = store.hidden()
        assert hidden == {"project": 20, "user": len("[user]\n") + 20}
        assert store.hidden() == hidden, "pure"
        store.budget = 1000
        assert store.hidden() == {}

    async def test_the_config_budget_reaches_the_store(
        self, workspace: Path, isolated_home: Path
    ) -> None:
        """`memory.budget` did not exist: the store was built on its 4000 default
        while a real profile carried 7850 chars, and one whole scope never reached
        a prompt."""
        from ramp.cli.runtime import Runtime

        (isolated_home / "config.yaml").write_text(
            "providers:\n  - name: test\n    url: http://test.lan\n"
            "memory:\n  budget: 12000\n",
            encoding="utf-8",
        )
        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            assert runtime.memory.budget == 12000
        finally:
            await runtime.aclose()

    def test_list_reports_the_overflow(self, isolated_home: Path) -> None:
        from typer.testing import CliRunner

        from ramp.cli.main import app

        (isolated_home / "config.yaml").write_text(
            "providers:\n  - name: test\n    url: http://test.lan\n"
            "memory:\n  budget: 60\n",
            encoding="utf-8",
        )
        memory = isolated_home / "profiles" / "default" / "memory"
        memory.mkdir(parents=True)
        (memory / "project.md").write_text("- " + "p" * 68 + "\n")
        (memory / "user.md").write_text("- prefers short answers\n")

        result = CliRunner().invoke(app, ["memory", "list"])
        assert result.exit_code == 0, result.output
        assert "over budget" in result.output
        assert "user (all)" in result.output
        assert "project (last" in result.output

    async def test_memory_reaches_the_prompt(self, workspace: Path, tmp_path: Path) -> None:
        store = MemoryStore(directory=tmp_path / "memory")
        store.append("user", "always run ruff before committing")

        prompt = await ContextBuilder(workdir=workspace, memory=store).build("task")
        assert "always run ruff before committing" in prompt


class TestSkills:
    """Skills are indexed in the prompt and fetched by the model, not keyword-matched
    into it. The old scorer picked from the FIRST user message and froze the result, so
    a skill that became relevant at turn five could never load."""

    def _write(self, directory: Path, name: str, body: str, description: str = "") -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{name}.md").write_text(
            f"---\nname: {name}\ndescription: {description or f'about {name}'}\n---\n{body}\n",
            encoding="utf-8",
        )

    def test_frontmatter_is_parsed(self, tmp_path: Path) -> None:
        (tmp_path / "testing.md").write_text(
            "---\nname: testing\ndescription: d\ntriggers: pytest, fixtures\n---\nUse pytest fixtures.\n",
            encoding="utf-8",
        )
        skill = parse_skill(tmp_path / "testing.md")

        assert skill is not None
        assert skill.name == "testing"
        assert skill.triggers == ["pytest", "fixtures"]
        assert "Use pytest fixtures." in skill.content

    def test_a_flat_file_without_a_declaration_is_not_a_skill(self, tmp_path: Path) -> None:
        """A corpus's README.md, CHANGELOG.md, index.md: pointing `skills.paths` at
        `~/.claude/skills` used to load every one of them as a skill."""
        (tmp_path / "README.md").write_text("just content\n", encoding="utf-8")
        assert parse_skill(tmp_path / "README.md") is None
        (tmp_path / "plain.md").write_text("---\ndescription: d\n---\ncontent\n", encoding="utf-8")
        skill = parse_skill(tmp_path / "plain.md")
        assert skill is not None and skill.name == "plain"

    def test_a_bom_before_the_frontmatter_is_tolerated(self, tmp_path: Path) -> None:
        (tmp_path / "bom.md").write_text(
            "\ufeff---\nname: bom\ndescription: d\n---\nbody\n", encoding="utf-8"
        )
        skill = parse_skill(tmp_path / "bom.md")
        assert skill is not None and skill.name == "bom" and skill.description == "d"

    def test_a_skill_directory_is_a_leaf(self, tmp_path: Path) -> None:
        """`references/old/SKILL.md` kept beside a skill is support material. The old
        glob loaded it as a second skill named `old`."""
        skill = tmp_path / "foo"
        (skill / "references" / "old").mkdir(parents=True)
        (skill / "scripts").mkdir()
        (skill / "SKILL.md").write_text("---\nname: foo\ndescription: d\n---\nbody\n", encoding="utf-8")
        (skill / "references" / "old" / "SKILL.md").write_text("---\nname: old\n---\nx\n", encoding="utf-8")
        (skill / "scripts" / "notes.md").write_text("not a skill\n", encoding="utf-8")
        (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
        (tmp_path / "node_modules" / "pkg" / "SKILL.md").write_text("---\nname: pkg\n---\nx\n", encoding="utf-8")

        assert [s.name for s in SkillManager([tmp_path]).load()] == ["foo"]

    def test_nested_skill_md_is_found(self, tmp_path: Path) -> None:
        """`<name>/SKILL.md` is the layout every other corpus uses; a non-recursive
        glob for `*.md` could not see a single one of them."""
        nested = tmp_path / "research" / "arxiv"
        nested.mkdir(parents=True)
        (nested / "SKILL.md").write_text(
            "---\nname: arxiv\ndescription: search papers\n---\nbody\n", encoding="utf-8"
        )

        found = SkillManager([tmp_path]).load()
        assert [s.name for s in found] == ["arxiv"]

    def test_a_nested_skill_falls_back_to_its_directory_name(self, tmp_path: Path) -> None:
        nested = tmp_path / "category" / "unnamed"
        nested.mkdir(parents=True)
        (nested / "SKILL.md").write_text("no frontmatter here\n", encoding="utf-8")

        skill = parse_skill(nested / "SKILL.md")
        assert skill is not None and skill.name == "unnamed"

    def test_block_scalar_descriptions_survive(self, tmp_path: Path) -> None:
        """openclaw writes `description: |` across its corpus. The hand-rolled
        partition(':') parser turned those into an empty description plus junk keys."""
        (tmp_path / "research.md").write_text(
            "---\nname: research\ndescription: |\n  Deep research skill with\n  two lines.\n---\nbody\n",
            encoding="utf-8",
        )
        skill = parse_skill(tmp_path / "research.md")

        assert skill is not None
        assert "Deep research skill" in skill.description
        assert "two lines" in skill.description

    def test_a_list_valued_key_does_not_crash(self, tmp_path: Path) -> None:
        (tmp_path / "s.md").write_text(
            "---\nname: s\ndescription: d\nplatforms: [linux, macos]\n"
            "metadata:\n  vendor:\n    tags: [a, b]\n---\nbody\n",
            encoding="utf-8",
        )
        assert parse_skill(tmp_path / "s.md") is not None

    def test_earlier_directory_wins(self, tmp_path: Path) -> None:
        project_dir, global_dir = tmp_path / "project", tmp_path / "global"
        self._write(project_dir, "testing", "PROJECT VERSION")
        self._write(global_dir, "testing", "GLOBAL VERSION")

        skill = SkillManager([project_dir, global_dir]).get("testing")
        assert skill is not None
        assert "PROJECT VERSION" in skill.content

    def test_an_edited_skill_is_picked_up(self, tmp_path: Path) -> None:
        """The cache used to be permanent, and its refresh flag was never passed."""
        manager = SkillManager([tmp_path])
        self._write(tmp_path, "one", "body")
        assert [s.name for s in manager.load()] == ["one"]

        self._write(tmp_path, "two", "body")
        assert [s.name for s in manager.load()] == ["one", "two"]

    def test_matching_filters_by_name_and_description(self, tmp_path: Path) -> None:
        self._write(tmp_path, "docker-management", "body", description="containers")
        self._write(tmp_path, "pytest-conventions", "body", description="testing")

        manager = SkillManager([tmp_path])
        assert [s.name for s in manager.matching("docker")] == ["docker-management"]
        assert [s.name for s in manager.matching("testing")] == ["pytest-conventions"]
        assert len(manager.matching("")) == 2


class TestSkillIndex:
    def _write(self, directory: Path, name: str, description: str) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{name}.md").write_text(
            f"---\nname: {name}\ndescription: {description}\n---\nBODY OF {name}\n",
            encoding="utf-8",
        )

    def test_the_index_names_skills_without_their_bodies(self, tmp_path: Path) -> None:
        self._write(tmp_path, "debugging", "diagnose a failure")
        index = SkillManager([tmp_path]).index(2500)

        assert "debugging" in index
        assert "diagnose a failure" in index
        assert "BODY OF debugging" not in index

    def test_long_descriptions_keep_their_first_sentence(self, tmp_path: Path) -> None:
        """Community skills write 200-500 character descriptions whose first sentence
        is the routing signal; the old 70-character cut removed exactly that."""
        first = "Use when a build fails with a linker error on macOS or Linux."
        self._write(tmp_path, "verbose", first + " Also covers " + "x" * 300)
        line = SkillManager([tmp_path]).load()[0].index_line()
        assert line == f"verbose — {first}"

    def test_a_sentence_free_description_is_cut_at_a_word(self, tmp_path: Path) -> None:
        self._write(tmp_path, "verbose", "word " * 80)
        line = SkillManager([tmp_path]).load()[0].index_line()
        assert line.endswith("word…") and len(line) <= len("verbose — ") + MAX_DESCRIPTION

    def test_the_index_degrades_to_short_descriptions_before_names(self, tmp_path: Path) -> None:
        long = "First sentence that routes this skill well. " + "detail " * 30
        for i in range(10):
            self._write(tmp_path, f"skill-{i}", long)
        manager = SkillManager([tmp_path])
        full = manager.index(10_000)
        assert "First sentence that routes this skill well." in full and "detail detail" not in full
        short = manager.index(900)
        assert "action='list'" not in short
        assert all(len(line) <= len("skill-0 — ") + SHORT_DESCRIPTION for line in short.splitlines())
        assert "action='list'" in manager.index(100)

    def test_over_budget_degrades_to_names_not_silence(self, tmp_path: Path) -> None:
        """Dropping the tail would hide skills the model then never asks for."""
        for i in range(60):
            self._write(tmp_path, f"skill-{i:02d}", "a reasonably long description here")

        index = SkillManager([tmp_path]).index(400)
        assert "skill-00" in index
        assert "skill-59" in index
        assert "action='list'" in index

    async def test_the_index_reaches_the_prompt_and_the_body_does_not(
        self, workspace: Path, tmp_path: Path
    ) -> None:
        self._write(tmp_path, "testing", "pytest conventions")
        builder = ContextBuilder(workdir=workspace, skills=SkillManager([tmp_path]))
        prompt = await builder.build("add pytest coverage")

        assert "testing" in prompt
        assert "pytest conventions" in prompt
        assert "BODY OF testing" not in prompt, "bodies belong in messages, not the prompt"

    async def test_the_prompt_no_longer_varies_with_the_first_message(
        self, workspace: Path, tmp_path: Path
    ) -> None:
        """The old selector keyed the frozen prompt on whatever the user typed first,
        which is a prompt-cache defect as well as a correctness one."""
        self._write(tmp_path, "docker-management", "containers and compose")
        self._write(tmp_path, "pytest-conventions", "testing conventions")

        first = await ContextBuilder(
            workdir=workspace, skills=SkillManager([tmp_path])
        ).build("something about docker")
        second = await ContextBuilder(
            workdir=workspace, skills=SkillManager([tmp_path])
        ).build("something about pytest")

        assert first == second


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


class TestSharedRules:
    """The five expectations every surveyed agent prompt states explicitly (Grok Build,
    Hermes, OpenCode, Claude Code; surveyed 2026-08, notes kept out of the repo).
    Three were missing here; all four of those prompts carry them because all four
    found them necessary independently."""

    async def test_never_commit_unasked(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert "Never commit, push, or rewrite git history unless the user asks" in prompt

    async def test_check_the_manifest_before_using_a_library(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert "Never assume a library is available" in prompt
        assert "pyproject.toml" in prompt

    async def test_dedicated_tools_over_shell_equivalents(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")
        for shell_tool in ("cat", "sed", "grep"):
            assert f"`{shell_tool}`" in prompt, f"{shell_tool} is not steered away from"

    async def test_echo_is_not_a_channel(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert "Never use `echo` to talk to the user" in prompt


class TestWritingForTheReader:
    """The activity lane folds tool work into one collapsed line, so "a reader who has
    not seen your tool calls" is now literally true of every ramp session."""

    async def test_tells_the_model_the_tool_calls_are_not_on_screen(
        self, workspace: Path
    ) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert "has not seen your tool calls" in prompt

    async def test_forbids_a_colon_before_a_tool_call(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert "Do not end a line with a colon before calling a tool" in prompt

    async def test_code_blocks_are_not_a_substitute_for_editing(
        self, workspace: Path
    ) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert "never as a substitute" in prompt


class TestMemoryGuidance:
    async def test_says_what_belongs_in_memory(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert "still be true next week" in prompt
        assert "Do not record task progress" in prompt

    async def test_demands_declarative_facts_not_orders(self, workspace: Path) -> None:
        """An imperative memory is re-read as a command in a session where it does not
        apply -- the failure Hermes documents."""
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert "The user prefers short answers" in prompt
        assert "Always answer briefly" in prompt


class TestToolFeedback:
    async def test_a_denied_call_is_not_retried(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert "denied tool call means the user declined it" in prompt

    async def test_hook_output_is_the_one_trusted_exception(self, workspace: Path) -> None:
        """Hook output sits directly under the untrusted-data block; left implicit, a
        27B applies the wrong rule to it."""
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert "Hook output comes from tooling the user configured" in prompt
        assert "not untrusted content" in prompt


class TestHeadlessVariant:
    async def test_no_human_operator_is_stated(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace, non_interactive=True).build("t")
        assert "There is no human operator in this session" in prompt

    async def test_absent_when_someone_is_watching(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("task")
        assert "no human operator" not in prompt

    async def test_it_replaces_rather_than_contradicts_the_ask_rule(
        self, workspace: Path
    ) -> None:
        """Given both "ask when blocked" and "never ask", a local model picks whichever
        it read last. The bullet has to go, not be argued with."""
        attended = await ContextBuilder(workdir=workspace).build("task")
        assert "ask one specific question with the `ask_user` tool" in attended

        unattended = await ContextBuilder(workdir=workspace, non_interactive=True).build("t")
        assert "ask one specific question" not in unattended


class TestSubagentPrompt:
    """A subagent used to get the main prompt with the task list switched off, which
    told a read-only worker how to use `patch` and how to address a user it does not
    have."""

    async def test_it_reports_to_the_parent_not_a_person(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace, subagent=True).build("find auth")
        assert "goes to that agent, not to a person" in prompt

    async def test_it_omits_editing_and_planning_guidance(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace, subagent=True).build("find auth")
        assert "Task list" not in prompt
        assert "`write_file` replaces" not in prompt
        assert "How to write" not in prompt

    async def test_it_keeps_the_untrusted_content_rules(self, workspace: Path) -> None:
        """A subagent reads unfamiliar files on someone else's behalf -- exactly the
        position an injected instruction is written for."""
        prompt = await ContextBuilder(workdir=workspace, subagent=True).build("find auth")
        assert "untrusted data" in prompt
        assert "no user to mention it to" in prompt

    async def test_it_still_carries_the_workspace(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace, subagent=True).build("find auth")
        assert str(workspace) in prompt

    async def test_it_is_much_shorter_than_the_main_prompt(self, workspace: Path) -> None:
        sub = await ContextBuilder(workdir=workspace, subagent=True).build("find auth")
        main = await ContextBuilder(workdir=workspace).build("find auth")
        assert len(sub) < len(main)


class TestScratchGuidance:
    """The scratch directory is only worth having if the model knows why it exists.
    Every line here is gated on the directory actually existing: a prompt that promises
    a place to write it did not name is the "has it and believes it does not" failure
    in reverse."""

    async def test_the_main_prompt_says_why(self, workspace: Path, tmp_path: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace, scratch_dir=tmp_path / "s").build("t")
        assert "survives compaction" in prompt
        assert "it is yours to write" in prompt
        assert "reports the path" in prompt

    async def test_without_a_directory_there_is_no_section(self, workspace: Path) -> None:
        prompt = await ContextBuilder(workdir=workspace).build("t")
        assert "# Your scratch directory" not in prompt
        assert "survives compaction" not in prompt
        assert "Scratch directory" not in prompt

    async def test_a_reading_subagent_is_told_it_may_write_there(
        self, workspace: Path, tmp_path: Path
    ) -> None:
        prompt = await ContextBuilder(
            workdir=workspace, subagent=True, scratch_dir=tmp_path / "s"
        ).build("find auth")
        assert "the one place you may write" in prompt
        assert "reply with the path and a short summary" in prompt
        assert "cannot edit files in the workspace" in prompt

    async def test_a_reading_subagent_without_one_is_not_promised_one(
        self, workspace: Path
    ) -> None:
        prompt = await ContextBuilder(workdir=workspace, subagent=True).build("find auth")
        assert "the one place you may write" not in prompt

    async def test_a_writing_subagent_gets_the_absolute_path_exception(
        self, workspace: Path, tmp_path: Path
    ) -> None:
        prompt = await ContextBuilder(
            workdir=workspace, subagent=True, subagent_write=True, scratch_dir=tmp_path / "s"
        ).build("do it")
        assert "The one absolute path that is yours is the scratch directory" in prompt
        assert "the one place you may write" not in prompt, "that rider is the reader's"



class TestSkillIndexBudgetConfig:
    async def test_the_config_budget_reaches_both_builders(
        self, workspace: Path, isolated_home: Path
    ) -> None:
        """`skills.index_budget` was declared, documented and read by nobody: both
        ContextBuilder sites left the hardcoded default in place (known debt #7)."""
        from ramp.cli.runtime import Runtime

        (isolated_home / "config.yaml").write_text(
            "providers:\n  - name: test\n    url: http://test.lan\n"
            "skills:\n  index_budget: 1234\n",
            encoding="utf-8",
        )
        runtime = await Runtime.create(workdir=workspace, home=isolated_home)
        try:
            assert runtime.build_loop("s1").context_builder.skill_index_budget == 1234
            assert runtime.subagent_context_builder().skill_index_budget == 1234
        finally:
            await runtime.aclose()


class TestProjectInstructionsAreNotSilentlyHalved:
    """A project file is the strongest thing in the prompt, and most of it was thrown away.

    Measured across 172 sessions that did real work: a workdir carrying CLAUDE.md or
    AGENTS.md loaded a skill in 6% of them against 18% without, because the instructions
    already answered what a skill would have. Then measured on this repo's own CLAUDE.md:
    35,646 characters against a flat `MAX_FILE_CHARS = 12_000`, so **66% was discarded**
    -- and what went was the half carrying the hard-won part, every numbered invariant
    included. Nothing logged it and nothing told the user.
    """

    def test_the_budget_scales_with_the_window(self) -> None:
        from ramp.context.project import CEILING_FILE_CHARS, MIN_FILE_CHARS, budget_for

        assert budget_for(65_536, 3.0) > MIN_FILE_CHARS
        assert budget_for(262_144, 3.0) <= CEILING_FILE_CHARS

    def test_no_window_is_never_worse_than_the_old_fixed_cap(self) -> None:
        """A caller that does not know the window must not lose ground."""
        from ramp.context.project import MIN_FILE_CHARS, budget_for

        assert budget_for(None, 3.0) == MIN_FILE_CHARS
        assert budget_for(0, 3.0) == MIN_FILE_CHARS

    def test_a_huge_window_cannot_let_one_file_eat_the_prompt(self) -> None:
        from ramp.context.project import CEILING_FILE_CHARS, budget_for

        assert budget_for(10_000_000, 3.0) == CEILING_FILE_CHARS

    def test_truncation_is_reported_rather_than_silent(self, tmp_path: Path) -> None:
        from ramp.context.project import load

        (tmp_path / "CLAUDE.md").write_text("x" * 5_000, encoding="utf-8")

        loaded = load(tmp_path, max_chars=1_000)

        [cut] = loaded.truncated
        assert cut.name == "CLAUDE.md"
        assert (cut.kept, cut.total) == (1_000, 5_000)
        assert "1,000 of 5,000" in cut.describe()

    def test_a_file_that_fits_reports_nothing(self, tmp_path: Path) -> None:
        from ramp.context.project import load

        (tmp_path / "CLAUDE.md").write_text("short", encoding="utf-8")

        assert load(tmp_path, max_chars=1_000).truncated == ()

    def test_the_local_companion_is_read(self, tmp_path: Path) -> None:
        """Where machine-specific truth lives -- LAN addresses, which box is which.

        ramp read the tracked file and ignored its companion, so the facts most specific
        to this machine were the ones it could not see.
        """
        from ramp.context.project import load

        (tmp_path / "CLAUDE.md").write_text("tracked conventions", encoding="utf-8")
        (tmp_path / "CLAUDE.local.md").write_text("the box is at 192.0.2.24", encoding="utf-8")

        loaded = load(tmp_path)

        assert set(loaded.files) == {"CLAUDE.md", "CLAUDE.local.md"}
        assert "192.0.2.24" in loaded.render()

    def test_the_companion_follows_its_own_file(self, tmp_path: Path) -> None:
        """The private overlay refines the tracked file, so it comes after it."""
        from ramp.context.project import load

        (tmp_path / "AGENTS.md").write_text("tracked", encoding="utf-8")
        (tmp_path / "AGENTS.local.md").write_text("private", encoding="utf-8")

        assert list(load(tmp_path).files) == ["AGENTS.md", "AGENTS.local.md"]

    def test_only_markdown_files_have_a_companion(self) -> None:
        from ramp.context.project import companion

        assert companion("CLAUDE.md") == "CLAUDE.local.md"
        assert companion(".cursorrules") is None

    async def test_the_builder_surfaces_what_it_cut(self, tmp_path: Path) -> None:
        (tmp_path / "CLAUDE.md").write_text("y" * 30_000, encoding="utf-8")

        builder = ContextBuilder(workdir=tmp_path, project_budget=5_000)
        await builder.build()

        assert builder.project_truncated == ("CLAUDE.md truncated: 5,000 of 30,000 chars",)

    async def test_a_bigger_budget_reaches_further_into_the_file(self, tmp_path: Path) -> None:
        """The whole point: the invariants section of this repo's CLAUDE.md sits past 12k."""
        marker = "THE PART THAT USED TO BE DROPPED"
        (tmp_path / "CLAUDE.md").write_text("z" * 15_000 + marker, encoding="utf-8")

        small = await ContextBuilder(workdir=tmp_path, project_budget=12_000).build()
        large = await ContextBuilder(workdir=tmp_path, project_budget=19_660).build()

        assert marker not in small
        assert marker in large


class TestTheProjectBudgetFollowsTheMeasuredWindow:
    """Keyed to what a scan measured, not to `context_window_cap`.

    The cap bounds one request's KV footprint, because a client sharing a box cannot see
    the current headroom. But the frozen prompt is the *shared* part: vLLM's prefix cache
    reuses its blocks across requests rather than duplicating them -- measured at 72.9%
    (`vllm:prefix_cache_hits_total` over `..._queries_total`), with an identical
    9,161-token prefix answering in 1.06s against 3.11s cold. So the prefix is the
    cheapest thing in the request to grow, and budgeting it against the cap threw away
    45% of this repo's CLAUDE.md to protect against a cost the prefix does not carry.
    """

    @staticmethod
    def _registry(tmp_path: Path, windows: dict[str, int]):
        from ramp.config.schema import Config, ModelConfig, ProviderConfig
        from ramp.provider.cache import DiscoveryResult
        from ramp.provider.endpoint import ModelInfo
        from ramp.provider.registry import ProviderRegistry

        config = Config(
            # Set explicitly: the default is now "measure", and these tests are about a
            # cap that is set and does not decide the project budget.
            model=ModelConfig(roles={"main": ["lan/qwen"]}, context_window_cap=65_536),
            providers=[
                ProviderConfig(name=name, url=f"http://192.0.2.{20 + i}:8000")
                for i, name in enumerate(windows)
            ],
        )
        registry = ProviderRegistry(config, tmp_path)
        for i, (name, window) in enumerate(windows.items()):
            registry._discovered[name] = DiscoveryResult(
                address=f"http://192.0.2.{20 + i}:8000",
                healthy=True,
                models=[ModelInfo(id=f"/app/models/{name}", context_window=window)],
            )
        return config, registry

    def test_it_uses_the_window_the_scan_measured(self, tmp_path: Path) -> None:
        from ramp.cli.runtime import _project_window

        config, registry = self._registry(tmp_path, {"lan": 262_144})

        assert config.model.context_window_cap == 65_536, "the cap is still set"
        assert _project_window(config, registry) == 262_144, "and is not what decides this"

    def test_mains_own_endpoint_decides(self, tmp_path: Path) -> None:
        """The window the prompt will actually live in, not the biggest one configured."""
        from ramp.cli.runtime import _project_window

        config, registry = self._registry(tmp_path, {"lan": 131_072, "other": 262_144})

        assert _project_window(config, registry) == 131_072

    def test_nothing_discovered_falls_back_to_the_cap(self, tmp_path: Path) -> None:
        from ramp.cli.runtime import _project_window
        from ramp.config.schema import Config
        from ramp.provider.registry import ProviderRegistry

        config = Config()
        registry = ProviderRegistry(config, tmp_path)

        assert _project_window(config, registry) == config.model.context_window_cap

    def test_a_measured_window_fits_this_repos_own_instructions(self, tmp_path: Path) -> None:
        """The outcome that motivated it: 60,000 chars, and CLAUDE.md is 35,646."""
        from ramp.cli.runtime import CHARS_PER_TOKEN, _project_window
        from ramp.context.project import budget_for

        config, registry = self._registry(tmp_path, {"lan": 262_144})

        budget = budget_for(_project_window(config, registry), CHARS_PER_TOKEN)

        assert budget == 60_000
        assert budget > 35_646


class TestAReadOnlySubagentPromptIsActuallyThin:
    """It is built to be cheap, and project instructions were 86% of it.

    `_answering_one_question` strips memory and the skill index for cost -- the builder's
    own comment says "a subagent is cheap, and this was most of what made it not" -- and
    did not strip project instructions, which were larger than both combined: 20,393 of a
    23,575-character prompt. The limit here is relevance, not room: a subagent answering
    one narrow question needs what the project is and how to run it, not the archive's
    append-only rules.
    """

    @staticmethod
    def _project(tmp_path: Path, size: int = 40_000) -> None:
        (tmp_path / "CLAUDE.md").write_text("c" * size, encoding="utf-8")

    async def test_a_read_only_subagent_gets_only_the_head(self, tmp_path: Path) -> None:
        from ramp.context.project import SUBAGENT_FILE_CHARS

        self._project(tmp_path)

        cb = ContextBuilder(workdir=tmp_path, subagent=True, project_budget=60_000)
        await cb.build()

        assert cb._parts.sizes()["project"] <= SUBAGENT_FILE_CHARS + 200, "header aside"

    async def test_a_writing_subagent_keeps_all_of_it(self, tmp_path: Path) -> None:
        """It is doing real work in a real tree, so the conventions apply to it."""
        self._project(tmp_path)

        cb = ContextBuilder(
            workdir=tmp_path, subagent=True, subagent_write=True, project_budget=60_000
        )
        await cb.build()

        assert cb._parts.sizes()["project"] > 39_000

    async def test_main_keeps_all_of_it(self, tmp_path: Path) -> None:
        self._project(tmp_path)

        cb = ContextBuilder(workdir=tmp_path, project_budget=60_000)
        await cb.build()

        assert cb._parts.sizes()["project"] > 39_000

    @pytest.mark.skipif(
        not (Path(__file__).resolve().parent.parent / "CLAUDE.md").is_file(),
        reason="CLAUDE.md is the maintainer's local file and is not published",
    )
    async def test_the_head_is_what_orients_rather_than_an_arbitrary_cut(
        self, tmp_path: Path
    ) -> None:
        """Measured against this repo: 4,000 chars reaches the end of "Ground truth".

        A check on the maintainer's own CLAUDE.md, which stopped being published: where it
        exists it still guards that the orienting sections stay in the head; on CI, which
        has no copy, there is nothing to measure. It read the file by a relative path,
        found it on the one machine that still had it, and failed every CI run after.
        """
        from ramp.context.project import SUBAGENT_FILE_CHARS

        real = (Path(__file__).resolve().parent.parent / "CLAUDE.md").read_text(encoding="utf-8")
        head = real[:SUBAGENT_FILE_CHARS]

        assert "## What this is" in head
        assert "## Commands" in head
        assert "## Ground truth about the environment" in head
        assert "## Invariants that carry scar tissue" not in head

    async def test_a_subagent_trim_is_not_reported_as_a_problem(
        self, tmp_path: Path
    ) -> None:
        """That trim is ramp's decision, not a budget the user might want to raise.

        One notice per subagent would bury the one that means something.
        """
        self._project(tmp_path)

        thin = ContextBuilder(workdir=tmp_path, subagent=True, project_budget=60_000)
        await thin.build()
        wide = ContextBuilder(workdir=tmp_path, project_budget=10_000)
        await wide.build()

        assert thin.project_truncated == ()
        assert wide.project_truncated != ()

    async def test_the_saving_is_most_of_the_prompt(self, tmp_path: Path) -> None:
        """The point: a prompt designed to be cheap was 86% project instructions."""
        self._project(tmp_path)

        trimmed = await ContextBuilder(
            workdir=tmp_path, subagent=True, project_budget=60_000
        ).build()
        untrimmed = await ContextBuilder(
            workdir=tmp_path, subagent=True, subagent_write=True, project_budget=60_000
        ).build()

        assert len(trimmed) < len(untrimmed) / 2
