"""Rendered view for notebooks too big to show raw.

A ``.ipynb`` is JSON, so ``read_file`` reads it and ``patch`` edits it — that part
works and ``documents.py`` deliberately leaves it alone. What breaks is size: one
executed plot cell carries its PNG as base64, and a notebook with a handful of charts
is megabytes of JSON in which the actual code is a rounding error. The default read
then spills, and the spill's head-and-tail sample is exactly the wrong sample for a
notebook, where the middle is the work.

This is ``skeleton.py``'s trade made for notebooks: an unranged read of an oversized
notebook renders the cells — source in full, outputs trimmed, binary blobs reduced to
one line naming what was elided — instead of the JSON. One deliberate difference from
the skeleton: the rendered lines are **not** file lines, because notebook source lives
inside JSON string escaping, so the view carries no line numbers at all and the header
tells the model to read the raw JSON with a range before editing. Numbering the view
would invite ``patch`` anchors that can never match the file.
"""

from __future__ import annotations

import json
import re

#: Lines of one output kept before eliding. Enough to see a result or the head of a
#: traceback; a full training log belongs behind a ranged raw read.
OUTPUT_LINES = 10

#: ANSI escapes, which jupyter tracebacks are full of.
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def looks_like_notebook(text: str) -> bool:
    """Cheap pre-check so a mis-suffixed file does not pay a JSON parse."""
    head = text.lstrip()[:200]
    return head.startswith("{") and '"cells"' in text[:5000]


def render_notebook(text: str) -> str | None:
    """The notebook's cells as readable text, or ``None`` if this is not one.

    ``None`` rather than raising: the caller falls back to the raw read, which is
    what a ``.ipynb`` that is not actually a notebook deserves.
    """
    try:
        data = json.loads(text)
    except ValueError:
        return None
    cells = data.get("cells") if isinstance(data, dict) else None
    if not isinstance(cells, list):
        return None

    parts: list[str] = []
    for index, cell in enumerate(cells, start=1):
        if not isinstance(cell, dict):
            continue
        kind = str(cell.get("cell_type", "code"))
        header = f"── cell {index} [{kind}]"
        count = cell.get("execution_count")
        if isinstance(count, int):
            header += f" · execution {count}"
        parts.append(header + " ──")
        parts.append(_join_source(cell.get("source")))
        for output in cell.get("outputs") or []:
            if isinstance(output, dict):
                parts.extend(_render_output(output))
    if not parts:
        return None
    return "\n".join(parts)


def _join_source(source: object) -> str:
    if isinstance(source, str):
        return source.rstrip("\n")
    if isinstance(source, list):
        return "".join(str(line) for line in source).rstrip("\n")
    return ""


def _render_output(output: dict[str, object]) -> list[str]:
    kind = str(output.get("output_type", ""))

    if kind == "stream":
        text = _ANSI.sub("", _join_source(output.get("text")))
        return _trimmed(f"[output: {output.get('name', 'stream')}]", text)

    if kind == "error":
        name = output.get("ename", "Error")
        value = _ANSI.sub("", str(output.get("evalue", "")))
        trace = output.get("traceback")
        lines = [f"[output: error] {name}: {value}"]
        if isinstance(trace, list) and trace:
            cleaned = _ANSI.sub("", "\n".join(str(frame) for frame in trace))
            frames = cleaned.split("\n")
            lines.extend(frames[:OUTPUT_LINES])
            if len(frames) > OUTPUT_LINES:
                lines.append(f"[… {len(frames) - OUTPUT_LINES} more traceback line(s)]")
        return lines

    if kind in ("execute_result", "display_data"):
        data = output.get("data")
        if not isinstance(data, dict):
            return []
        rendered: list[str] = []
        for mime, content in data.items():
            if mime == "text/plain":
                rendered.extend(_trimmed("[output]", _join_source(content)))
            else:
                # The blob is the whole reason this module exists. Size it in the
                # decoded JSON string, which is close enough to name the elision.
                if isinstance(content, str):
                    size = len(content)
                elif isinstance(content, list):
                    size = sum(len(str(part)) for part in content)
                else:
                    size = 0
                rendered.append(f"[output: {mime}, ~{max(1, size // 1024)} KB — not shown]")
        return rendered

    return []


def _trimmed(label: str, text: str) -> list[str]:
    lines = text.rstrip("\n").split("\n")
    kept = lines[:OUTPUT_LINES]
    result = ([label] if label else []) + kept
    if len(lines) > OUTPUT_LINES:
        result.append(f"[… {len(lines) - OUTPUT_LINES} more output line(s)]")
    return result
