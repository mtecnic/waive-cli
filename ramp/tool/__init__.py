"""Typed tool registry with AST self-discovery (ARCH.md §2)."""

from ramp.tool.base import ServiceGate, ToolBase, ToolContext, ToolResult
from ramp.tool.registry import (
    ToolRegistry,
    default_registry,
    register,
    set_default_registry,
)
from ramp.tool.schema import describe_tools, model_to_json_schema

__all__ = [
    "ServiceGate",
    "ToolBase",
    "ToolContext",
    "ToolRegistry",
    "ToolResult",
    "default_registry",
    "describe_tools",
    "model_to_json_schema",
    "register",
    "set_default_registry",
]
