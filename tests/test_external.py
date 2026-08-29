"""Reads outside the workspace, decided by policy rather than by blanket refusal.

`external_directory` was declared in every preset and consulted by nobody. Now
`resolve_readable` gives it its documented meaning, for reads only: deny under
safe/plan, ask under dev, allowed under auto -- and writes outside the workspace stay
hard-refused everywhere, which is half of what these tests pin.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ramp.config.schema import PermissionConfig
from ramp.permission.manager import PermissionManager
from ramp.tool.base import ToolContext
from ramp.tool.registry import ToolRegistry


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """A real file that is emphatically not in the workspace."""
    target = tmp_path / "elsewhere" / "notes.txt"
    target.parent.mkdir()
    target.write_text("outside content\n")
    return target


@pytest.fixture
def registry() -> ToolRegistry:
    r = ToolRegistry()
    r.discover()
    return r


def context(workspace: Path, mode: str, **kwargs: object) -> ToolContext:
    return ToolContext(
        session_id="s1",
        workdir=workspace,
        permission=PermissionManager(
            PermissionConfig(mode=mode),  # type: ignore[arg-type]
            non_interactive=True,
        ),
        **kwargs,  # type: ignore[arg-type]
    )


class TestReadsOutsideTheWorkspace:
    async def test_auto_allows(self, registry: ToolRegistry, workspace: Path, outside: Path) -> None:
        result = await registry.execute(
            "read_file", {"path": str(outside)}, context(workspace, "auto")
        )
        assert not result.is_error, result.content
        assert "outside content" in result.content

    @pytest.mark.parametrize("mode", ["safe", "plan"])
    async def test_safe_and_plan_deny(
        self, registry: ToolRegistry, workspace: Path, outside: Path, mode: str
    ) -> None:
        result = await registry.execute(
            "read_file", {"path": str(outside)}, context(workspace, mode)
        )
        assert result.is_error
        assert "external_directory" in result.content

    async def test_dev_routes_to_the_ask_path(
        self, registry: ToolRegistry, workspace: Path, outside: Path
    ) -> None:
        """Under dev the policy is "ask" -- the handler decides, and its answer holds."""
        asked: list[str] = []

        async def grant(request) -> tuple[bool, bool]:
            asked.append(request.action)
            return True, False

        ctx = context(workspace, "dev")
        ctx.permission.non_interactive = False
        ctx.permission.set_handler(grant)
        result = await registry.execute("read_file", {"path": str(outside)}, ctx)
        assert not result.is_error
        assert asked == ["external_directory"]

    async def test_dev_unattended_is_a_refusal_not_a_hang(
        self, registry: ToolRegistry, workspace: Path, outside: Path
    ) -> None:
        result = await registry.execute(
            "read_file", {"path": str(outside)}, context(workspace, "dev")
        )
        assert result.is_error

    async def test_list_dir_and_search_follow_the_same_policy(
        self, registry: ToolRegistry, workspace: Path, outside: Path
    ) -> None:
        where = str(outside.parent)
        allowed = await registry.execute("list_dir", {"path": where}, context(workspace, "auto"))
        denied = await registry.execute("list_dir", {"path": where}, context(workspace, "safe"))
        assert not allowed.is_error
        assert denied.is_error

    async def test_inside_the_workspace_never_consults_the_policy(
        self, registry: ToolRegistry, workspace: Path
    ) -> None:
        """The escape is never raised, so safe mode reads its own workspace freely."""
        (workspace / "inside.txt").write_text("fine\n")
        result = await registry.execute(
            "read_file", {"path": "inside.txt"}, context(workspace, "safe")
        )
        assert not result.is_error

    async def test_spill_roots_never_consult_it(
        self, registry: ToolRegistry, workspace: Path, tmp_path: Path
    ) -> None:
        """ramp's own spill files stay readable in every mode -- refusing the read it
        just told the model to make is a dead end."""
        spill_root = tmp_path / "spill"
        spill_root.mkdir()
        spill = spill_root / "output.txt"
        spill.write_text("the full output\n")
        ctx = context(workspace, "safe", read_roots=[spill_root])
        result = await registry.execute("read_file", {"path": str(spill)}, ctx)
        assert not result.is_error


class TestWritesStayHardRefused:
    @pytest.mark.parametrize("mode", ["safe", "dev", "auto"])
    async def test_write_outside_is_refused_in_every_mode(
        self, registry: ToolRegistry, workspace: Path, tmp_path: Path, mode: str
    ) -> None:
        """The policy's `auto` must never leak into writes -- that grant is not ours
        to give from a preset table."""
        target = tmp_path / "elsewhere" / "planted.txt"
        target.parent.mkdir(exist_ok=True)
        result = await registry.execute(
            "write_file", {"path": str(target), "content": "x"}, context(workspace, mode)
        )
        assert result.is_error
        assert not target.exists()
