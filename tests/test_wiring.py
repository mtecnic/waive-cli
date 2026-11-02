"""Gates against the delete-permission-with-no-tool class of hole.

``scripts/uncalled.py`` cannot see an enum member with no raise, a registry tool
with no presentation row, or a preset action no builtin emits. These tests can.
"""

from __future__ import annotations

import ast
from pathlib import Path

import ramp
from ramp.config.preset import PERMISSION_PRESETS
from ramp.error.types import UNUSED_TOOL_ERROR_KINDS, ToolErrorKind
from ramp.tool.registry import ToolRegistry
from ramp.tui.lane import CHARMS, MAX_CHARMS
from ramp.tui.presentation import PRESENTATIONS, Kind


def _builtin_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.discover()
    return registry


class TestPresentationCoversTheRegistry:
    def test_every_builtin_has_a_presentation_row(self) -> None:
        names = {tool.name for tool in _builtin_registry().all_tools}
        missing = names - set(PRESENTATIONS)
        assert not missing, f"no presentation row: {sorted(missing)}"


class TestLaneCoversEveryKind:
    def test_every_kind_has_charms(self) -> None:
        for kind in Kind:
            assert len(CHARMS[kind]) >= MAX_CHARMS, f"{kind} would index out of range"


class TestPresetActionsHaveATool:
    def test_every_preset_action_except_external_directory_is_emitted(self) -> None:
        emitted = {
            tool.permission_action
            for tool in _builtin_registry().all_tools
            if tool.permission_action
        }
        declared: set[str] = set()
        for table in PERMISSION_PRESETS.values():
            declared.update(table)
        # external_directory is consulted by `resolve_readable`, mcp_sampling by
        # `Runtime._mcp_sample` -- both real, neither a tool's own action.
        missing = (declared - {"external_directory", "mcp_sampling"}) - emitted
        assert not missing, f"preset action with no tool: {sorted(missing)}"


class TestErrorKindsAreRaisedOrListed:
    def test_every_kind_is_raised_in_ramp_or_listed_unused(self) -> None:
        used = _kind_names_raised()
        for kind in ToolErrorKind:
            name = kind.name
            if kind in UNUSED_TOOL_ERROR_KINDS:
                assert name not in used, (
                    f"{kind} is in UNUSED_TOOL_ERROR_KINDS but raised in ramp/"
                )
            else:
                assert name in used, (
                    f"{kind} has no raise site; add one or list it in UNUSED_TOOL_ERROR_KINDS"
                )

    def test_unused_kinds_are_real_members(self) -> None:
        for kind in UNUSED_TOOL_ERROR_KINDS:
            assert kind in ToolErrorKind


def _kind_names_raised() -> set[str]:
    """``ToolErrorKind.NAME`` attribute reads in ``ramp/``, excluding the enum module."""
    used: set[str] = set()
    root = Path(ramp.__file__).resolve().parent
    skip = root / "error" / "types.py"
    members = set(ToolErrorKind.__members__)
    for path in root.rglob("*.py"):
        if "skills" in path.parts or path == skip:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr in members
                and isinstance(node.value, ast.Name)
                and node.value.id == "ToolErrorKind"
            ):
                used.add(node.attr)
    return used
