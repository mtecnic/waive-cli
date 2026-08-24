"""Pydantic model -> JSON Schema for function calling (ARCH.md §2).

Pydantic's raw ``model_json_schema()`` is not suitable to hand to a model directly:
it carries ``title`` on every property, hoists nested models into ``$defs`` with
``$ref`` pointers that many local servers' grammar backends handle poorly, and renders
optionals as ``anyOf`` with a null branch.

This module flattens all of that. Every token of schema noise is a token not spent on
the actual task, and vLLM's guided decoding is measurably more reliable on flat
schemas.
"""

from __future__ import annotations

from copy import deepcopy
from functools import cache
from typing import Any

from pydantic import BaseModel

# Keys that carry no meaning for a model choosing arguments.
_STRIP_KEYS = frozenset({"title", "additionalProperties"})


@cache
def _build(model: type[BaseModel]) -> dict[str, Any]:
    raw = model.model_json_schema(ref_template="#/$defs/{model}")
    defs = raw.pop("$defs", {})
    schema = _clean(raw, defs)

    # Function parameters must always be an object schema, even with no fields.
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    return schema


def model_to_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Render a Pydantic model as a clean JSON Schema object.

    Cached per class, and deep-copied on the way out. A model's schema cannot change
    once the class exists, but this was rebuilt from Pydantic on every call --
    `model_json_schema()` plus a full recursive clean, measured at 4.63 ms for ramp's 17
    tools, two to four times an iteration. The copy is what keeps the cache safe from a
    caller that edits the result, which `TerminalTool.json_schema` now does.
    """
    return deepcopy(_build(model))


def _clean(node: Any, defs: dict[str, Any], depth: int = 0) -> Any:
    """Recursively inline $refs, drop noise, and collapse nullable unions."""
    if depth > 12:  # cycle guard; no realistic tool schema is this deep
        return node
    if isinstance(node, list):
        return [_clean(item, defs, depth + 1) for item in node]
    if not isinstance(node, dict):
        return node

    if "$ref" in node:
        resolved = _resolve_ref(node["$ref"], defs)
        if resolved is not None:
            merged = {**resolved, **{k: v for k, v in node.items() if k != "$ref"}}
            return _clean(merged, defs, depth + 1)

    if "anyOf" in node:
        collapsed = _collapse_nullable(node, defs, depth)
        if collapsed is not None:
            return collapsed

    cleaned: dict[str, Any] = {}
    for key, value in node.items():
        if key in _STRIP_KEYS and depth > 0:
            continue
        if key == "title" and depth == 0:
            continue
        cleaned[key] = _clean(value, defs, depth + 1)
    return cleaned


def _resolve_ref(ref: str, defs: dict[str, Any]) -> dict[str, Any] | None:
    if not ref.startswith("#/$defs/"):
        return None
    target = defs.get(ref.removeprefix("#/$defs/"))
    return target if isinstance(target, dict) else None


def _collapse_nullable(node: dict[str, Any], defs: dict[str, Any], depth: int) -> Any:
    """Turn ``anyOf: [T, null]`` into ``T``.

    An optional argument is already expressed by its absence from ``required``; the
    null branch only invites the model to send an explicit null.
    """
    options = node.get("anyOf")
    if not isinstance(options, list):
        return None

    non_null = [o for o in options if not (isinstance(o, dict) and o.get("type") == "null")]
    if len(non_null) != 1 or len(non_null) == len(options):
        return None

    merged = {**non_null[0], **{k: v for k, v in node.items() if k != "anyOf"}}
    return _clean(merged, defs, depth)


def describe_tools(schemas: list[dict[str, Any]]) -> str:
    """One-line-per-tool summary, for logs and the /tools command."""
    lines = []
    for schema in schemas:
        function = schema.get("function", {})
        name = function.get("name", "?")
        params = function.get("parameters", {}).get("properties", {})
        required = set(function.get("parameters", {}).get("required", []))
        signature = ", ".join(
            f"{key}" if key in required else f"{key}?" for key in params
        )
        lines.append(f"{name}({signature})")
    return "\n".join(lines)
