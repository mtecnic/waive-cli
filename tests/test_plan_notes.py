"""What plan mode may still write: notes, and nothing of the user's.

Plan mode's guarantee -- the project does not change until the plan is approved -- used
to be enforced by withholding every mutating tool, which also withheld the plan file the
mode exists to produce. Now `write_file`, `patch` and `memory` survive the registry gate
and carry the guarantee themselves. These tests are that guarantee's new home: every
refusal here is a project file that must stay byte-identical, and every success is agent
bookkeeping whose loss costs no user work.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.config.preset import preset_policy
from ramp.config.schema import DEFAULT_PLAN_NOTES, PermissionConfig
from ramp.context.memory import MemoryStore
from ramp.permission.manager import PermissionManager
from ramp.permission.notes import is_plan_note, note_patterns
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


def context(workspace: Path, **kwargs: object) -> ToolContext:
    return ToolContext(
        session_id="s1",
        workdir=workspace,
        permission=PermissionManager(PermissionConfig(mode="plan")),
        read_only=True,
        **kwargs,  # type: ignore[arg-type]
    )


@pytest.fixture
def registry() -> ToolRegistry:
    r = ToolRegistry()
    r.discover()
    return r


class TestThePredicate:
    @pytest.mark.parametrize(
        "path",
        [
            "PLAN.md",
            "docs/PLAN.md",
            "migration.plan.md",
            "NOTES.md",
            "DEVLOG.md",
            "devlog/2026-08-24.md",
            "logs/scan.log",
            "build/output.log",
        ],
    )
    def test_bookkeeping_paths_are_notes(self, workspace: Path, path: str) -> None:
        assert is_plan_note(workspace / path, workspace, DEFAULT_PLAN_NOTES)

    @pytest.mark.parametrize(
        "path",
        [
            "src/main.py",
            "README.md",
            "pyproject.toml",
            ".env",
            "PLAN.md.py",
            "plans.md",
        ],
    )
    def test_project_paths_are_not(self, workspace: Path, path: str) -> None:
        assert not is_plan_note(workspace / path, workspace, DEFAULT_PLAN_NOTES)

    def test_a_note_name_outside_the_workdir_is_not_a_note(
        self, workspace: Path, tmp_path: Path
    ) -> None:
        """The carve-out must not be the one place that forgets the workspace guard."""
        assert not is_plan_note(tmp_path / "PLAN.md", workspace, DEFAULT_PLAN_NOTES)

    def test_patterns_come_from_config_with_a_default(self) -> None:
        assert note_patterns(None) == DEFAULT_PLAN_NOTES

        class Cfg:
            permission = PermissionConfig(plan_notes=["only-this.md"])

        assert note_patterns(Cfg()) == ("only-this.md",)


class TestWritingWhilePlanning:
    async def test_the_plan_file_can_be_written(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        result = await registry.execute(
            "write_file", {"path": "PLAN.md", "content": "# The plan\n"}, context(workspace)
        )
        assert not result.is_error, result.content
        assert (workspace / "PLAN.md").read_text() == "# The plan\n"

    async def test_a_devlog_can_be_appended_by_patch(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        (workspace / "DEVLOG.md").write_text("# Devlog\n")
        result = await registry.execute(
            "patch",
            {"path": "DEVLOG.md", "old_string": "# Devlog\n", "new_string": "# Devlog\n- found it\n"},
            context(workspace),
        )
        assert not result.is_error, result.content
        assert "found it" in (workspace / "DEVLOG.md").read_text()

    async def test_a_project_file_is_refused_and_untouched(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        before = "def main() -> None: ...\n"
        (workspace / "main.py").write_text(before)

        result = await registry.execute(
            "write_file", {"path": "main.py", "content": "pwned"}, context(workspace)
        )
        assert result.is_error
        assert "plan mode" in result.content
        assert (workspace / "main.py").read_text() == before

    async def test_the_refusal_names_the_allowed_patterns(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        """The model is the audience: 'denied' produces a retry, the list produces PLAN.md."""
        result = await registry.execute(
            "write_file", {"path": "src/new.py", "content": "x"}, context(workspace)
        )
        assert result.is_error
        assert "PLAN.md" in result.content

    async def test_patch_refuses_project_files_identically(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        before = "a = 1\n"
        (workspace / "config.py").write_text(before)
        result = await registry.execute(
            "patch",
            {"path": "config.py", "old_string": "a = 1", "new_string": "a = 2"},
            context(workspace),
        )
        assert result.is_error
        assert "plan mode" in result.content
        assert (workspace / "config.py").read_text() == before

    async def test_the_config_can_narrow_what_counts_as_a_note(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        class Cfg:
            permission = PermissionConfig(plan_notes=["scratch.md"])

        ctx = context(workspace, config=Cfg())
        ok = await registry.execute(
            "write_file", {"path": "scratch.md", "content": "x"}, ctx
        )
        refused = await registry.execute(
            "write_file", {"path": "PLAN.md", "content": "x"}, ctx
        )
        assert not ok.is_error
        assert refused.is_error

    async def test_off_plan_mode_the_gate_does_not_exist(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        ctx = context(workspace)
        ctx.read_only = False
        result = await registry.execute(
            "write_file", {"path": "src/new.py", "content": "x"}, ctx
        )
        assert not result.is_error


class TestMemoryWhilePlanning:
    async def test_memory_still_works(self, registry: ToolRegistry, workspace: Path, tmp_path: Path) -> None:
        """Memory writes land in the profile, never the workspace -- a planning agent
        that cannot remember what it learned re-derives it next session."""
        store = MemoryStore(directory=tmp_path / "profile" / "memory")
        result = await registry.execute(
            "memory",
            {"action": "add", "scope": "project", "content": "uses vLLM 0.27.1"},
            context(workspace, memory=store),
        )
        assert not result.is_error, result.content
        assert "vLLM" in store.read("project")
        # And nothing appeared in the workspace.
        assert list(workspace.iterdir()) == []


class TestUnattended:
    """The point of the preset: a plan-mode run with nobody watching never blocks."""

    def test_nothing_that_survives_plan_mode_asks(self, registry: ToolRegistry, workspace: Path) -> None:
        ctx = context(workspace)
        for tool in registry.available(ctx):
            action = tool.permission_action
            if action is None:
                continue
            # `bash` is "ask" in the table, but terminal resolves its own action per
            # call and read-only commands carry none -- proven in test_readonly_shell.
            if tool.name == "terminal":
                continue
            assert preset_policy("plan", action) == "auto", (tool.name, action)

    def test_the_network_is_open_but_deletion_is_not(self) -> None:
        assert preset_policy("plan", "network") == "auto"
        assert preset_policy("plan", "read") == "auto"
        assert preset_policy("plan", "delete") == "deny"

    def test_an_explicit_deny_rule_still_wins(self, workspace: Path) -> None:
        """`.env` protection must survive the preset's autos -- rules match first."""
        manager = PermissionManager(
            PermissionConfig(
                mode="plan",
                rules=[{"action": "write", "policy": "deny", "path_pattern": "**/.env*"}],  # type: ignore[list-item]
            )
        )
        assert manager.policy_for("write", ".env") == "deny"
        assert manager.policy_for("write", "PLAN.md") == "auto"
