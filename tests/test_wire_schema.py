"""The `--json` / `waive serve` wire format is a contract, not whatever the dataclasses
happen to hold today."""

from __future__ import annotations

import dataclasses
import io
import json
import re
from pathlib import Path

from ramp.cli.jsonl import JsonRenderer
from ramp.session import events as ev
from ramp.session.events import EVENT_NAMES, WIRE_FIELDS, WIRE_OMITTED, WIRE_SCHEMA

DOC = Path(__file__).parent.parent / "docs" / "EVENTS.md"


def test_every_dataclass_field_is_on_the_wire_or_deliberately_off() -> None:
    """Adding a field to an event must be a decision about the public stream."""
    for cls, name in EVENT_NAMES.items():
        fields = {f.name for f in dataclasses.fields(cls)}
        listed = set(WIRE_FIELDS[name])
        omitted = WIRE_OMITTED.get(name, frozenset())
        undecided = fields - listed - omitted
        assert not undecided, f"{name}: decide whether {sorted(undecided)} go on the wire"


def test_every_event_type_has_a_field_list() -> None:
    assert set(EVENT_NAMES.values()) == set(WIRE_FIELDS)


def test_the_document_lists_every_type_and_field() -> None:
    text = DOC.read_text()
    assert f"Schema version: {WIRE_SCHEMA}" in text
    for name, fields in WIRE_FIELDS.items():
        section = re.search(rf"^### `{name}`\n(.*?)(?=^### |\Z)", text, re.M | re.S)
        assert section is not None, f"docs/EVENTS.md has no section for {name}"
        for field in fields:
            assert f"`{field}`" in section.group(1), f"{name}.{field} is undocumented"


def test_lines_carry_seq_and_ts_in_order() -> None:
    out = io.StringIO()
    renderer = JsonRenderer(out=out)
    renderer.handle(ev.StatusEvent("one"))
    renderer.handle(ev.TextDeltaEvent("two"))
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [line["seq"] for line in lines] == [0, 1]
    assert all(line["ts"].endswith("+00:00") for line in lines)
    assert lines[0] == {"type": "status", "text": "one", "level": "info", "seq": 0, "ts": lines[0]["ts"]}


def test_a_ui_only_field_does_not_leak() -> None:
    """Simulated: a field present on the object but absent from the list stays off."""
    event = ev.DoomLoopEvent("terminal", 3)
    wire = ev.to_wire(event)
    assert set(wire) == {"type", "tool_name", "repeat_count"}
