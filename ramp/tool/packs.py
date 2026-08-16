"""Toolsets -- enabling and disabling tools in groups (ARCH.md §2).

Every tool declares a ``toolset``. A pack is that grouping made addressable, so a
profile can say "no shell in this environment" without listing every terminal tool by
name, and so a subagent can be given a deliberately narrow surface.

Fewer tools is often better: a model choosing among six relevant tools is more reliable
than one choosing among twenty, and every schema costs context on every turn.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ramp.tool.registry import ToolRegistry

# Named groups, with the toolsets each contains.
PACKS: dict[str, tuple[str, ...]] = {
    "core": ("file", "planning"),
    "file": ("file",),
    "shell": ("terminal",),
    "memory": ("memory",),
    "mcp": ("mcp",),
    # Everything a read-only investigation needs.
    "readonly": ("file", "planning", "memory"),
}


@dataclass(slots=True)
class PackSelection:
    """Which tools a session should see."""

    enabled: set[str] = field(default_factory=set)
    disabled_tools: set[str] = field(default_factory=set)

    def allows(self, toolset: str, tool_name: str) -> bool:
        if tool_name in self.disabled_tools:
            return False
        return not self.enabled or toolset in self.enabled


def resolve(packs: list[str] | None, disabled: list[str] | None = None) -> PackSelection:
    """Turn pack names into the toolsets they cover.

    An unknown pack name is treated as a literal toolset, so a custom toolset works
    without having to be registered here first.
    """
    enabled: set[str] = set()
    for name in packs or []:
        enabled.update(PACKS.get(name, (name,)))
    return PackSelection(enabled=enabled, disabled_tools=set(disabled or []))


def describe(registry: ToolRegistry) -> dict[str, list[str]]:
    """Tool names grouped by toolset, for `ramp tools` and for debugging."""
    grouped: dict[str, list[str]] = {}
    for tool in registry.all_tools:
        grouped.setdefault(tool.toolset, []).append(tool.name)
    return {key: sorted(value) for key, value in sorted(grouped.items())}
