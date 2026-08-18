"""Changing one setting without rewriting the file around it.

`ramp config` has always been read-only, and settings were changed by hand. A toggle
needs to persist, which means writing YAML back -- and the obvious way to do that,
`yaml.safe_load` then `yaml.safe_dump`, silently destroys the file. The shipped
`~/.ramp/config.yaml` is hand-written and commented:

    permission:
      # safe = ask before editing | dev = auto-edit, ask before shell | auto = no prompts
      mode: dev

A round-trip returns valid YAML with every one of those comments gone, key order
reshuffled, and no indication anything was lost. Someone flipping a toggle would not
expect to lose the notes explaining the rest of their configuration.

So this edits lines instead. It handles exactly one shape -- a scalar directly under a
top-level section -- because that is what a toggle needs, and a general YAML editor is a
much larger thing to get right.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ramp.util.fs import atomic_write_bytes
from ramp.util.log import get_logger

log = get_logger(__name__)


class ConfigWriteError(Exception):
    """The setting could not be written, and the file was left alone."""


def _render(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    # Quote anything YAML would read as something other than a plain string.
    if text == "" or re.search(r"[:#\[\]{},&*?|<>=!%@`\"']", text) or text.strip() != text:
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return text


def set_scalar(path: Path, section: str, key: str, value: Any) -> None:
    """Set ``section.key`` in a YAML file, leaving the rest byte-for-byte intact.

    Creates the file, or the section, if either is missing. Raises ``ConfigWriteError``
    rather than writing something it is not sure about.
    """
    rendered = f"{key}: {_render(value)}"

    if not path.exists():
        atomic_write_bytes(path, f"{section}:\n  {rendered}\n".encode())
        return

    try:
        original = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigWriteError(f"could not read {path}: {exc}") from exc

    lines = original.splitlines()
    section_at = next(
        (i for i, line in enumerate(lines) if line.rstrip() == f"{section}:"), None
    )

    if section_at is None:
        trailer = "" if original.endswith("\n") else "\n"
        atomic_write_bytes(
            path, (original + f"{trailer}\n{section}:\n  {rendered}\n").encode()
        )
        return

    # Walk the section's body: indented lines and blanks, stopping at the next
    # top-level key. Comments inside it are body too, and stay where they are.
    end = len(lines)
    for i in range(section_at + 1, len(lines)):
        line = lines[i]
        if line.strip() and not line[0].isspace():
            end = i
            break

    pattern = re.compile(rf"^(\s+){re.escape(key)}\s*:")
    for i in range(section_at + 1, end):
        match = pattern.match(lines[i])
        if match:
            lines[i] = f"{match.group(1)}{rendered}"
            break
    else:
        # Insert after the last non-blank line of the section, so a trailing blank
        # separating it from the next section survives.
        insert_at = end
        while insert_at > section_at + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        indent = _indent_of(lines, section_at, end)
        lines.insert(insert_at, f"{indent}{rendered}")

    atomic_write_bytes(path, ("\n".join(lines) + "\n").encode())
    log.info("set %s.%s in %s", section, key, path)


def _indent_of(lines: list[str], section_at: int, end: int) -> str:
    """Match the section's existing indentation rather than assuming two spaces."""
    for i in range(section_at + 1, end):
        stripped = lines[i].strip()
        if stripped and not stripped.startswith("#"):
            return lines[i][: len(lines[i]) - len(lines[i].lstrip())]
    return "  "
