"""Undo the argument mistakes models actually make, before validation sees them.

Measured in the session store, 2026-09-25 to 2026-10-25: delegate failed 8 of 17 calls
and todo 7 of 94, nearly all on shape rather than meaning. A list field arrived as a
JSON-encoded string (`"goals": "[\\"List the six ...\\"]"`) or as one bare string, and a
list of strings arrived as objects (`{"content": ..., "status": "pending"}`). Each cost a
whole round to be told so, and the reissue was the same intent in the right shape.

Only shape is repaired, and only where the intent is unambiguous. Anything still invalid
fails validation exactly as before and reaches the model as an error (invariant 1).
"""

from __future__ import annotations

import json
import types
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel

#: The keys an object written in place of a string carries its text under, in the order
#: they are tried. Every one of these was seen in a failed call.
LEAD_KEYS = ("goal", "question", "task", "prompt", "content", "text", "description", "title")


def _is_list(annotation: Any) -> bool:
    """Whether a field's annotation is a list, optionally inside `| None`."""
    if get_origin(annotation) is list:
        return True
    if get_origin(annotation) in (Union, types.UnionType):
        return any(_is_list(arg) for arg in get_args(annotation))
    return False


def loosen(model: type[BaseModel], raw: dict[str, Any]) -> dict[str, Any]:
    """Turn a string given for a list field into the list it meant.

    A JSON-encoded list is decoded; any other non-empty string becomes a one-item list.
    An empty string is left alone -- it means nothing, and inventing `[""]` from it
    would be a guess.
    """
    loosened = raw
    for name, field in model.model_fields.items():
        key = field.alias or name
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip() or not _is_list(field.annotation):
            continue
        try:
            decoded = json.loads(value)
        except ValueError:
            decoded = None
        loosened = {**loosened, key: decoded if isinstance(decoded, list) else [value]}
    return loosened


def fold_object(item: dict[str, Any], *, skip: tuple[str, ...] = ()) -> str | None:
    """The one string an object written in place of a string means, or None.

    The first lead key carrying text leads; every other field follows as a labelled
    line, so nothing the model meant to pass on is dropped. `skip` names fields the
    caller reads itself (todo's `status`). None when no lead key carries text: that
    object is not a string in disguise, and validation should say so.
    """
    lead_key = next((k for k in LEAD_KEYS if isinstance(item.get(k), str)), None)
    if lead_key is None:
        return None
    rest = [
        f"{k}: {v}"
        for k, v in item.items()
        if k != lead_key and k not in skip and v not in (None, "")
    ]
    return "\n".join([item[lead_key], *rest])
