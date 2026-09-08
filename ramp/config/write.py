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

So this edits lines instead, one shape at a time, and refuses anything it is not sure
about rather than guessing. A general YAML editor is a much larger thing to get right;
three specific ones are not:

``set_scalar``   a scalar directly under a top-level section     (a toggle)
``set_block``    a nested mapping under a section key            (``model.roles``)
``merge_list``   append to a top-level list of mappings          (``providers``)

`set_block` and `merge_list` exist because a scan writes a role tree and an endpoint
list, and neither is a scalar. They share `set_scalar`'s contract exactly: everything
outside the region being written comes out byte-for-byte, including comments, key order,
and blank lines.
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
    section_at, end = _locate(lines, section)

    if section_at is None:
        trailer = "" if original.endswith("\n") else "\n"
        atomic_write_bytes(
            path, (original + f"{trailer}\n{section}:\n  {rendered}\n").encode()
        )
        return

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


def _locate(lines: list[str], section: str) -> tuple[int | None, int]:
    """Find a top-level section and the end of its body.

    The body is every indented line and blank after it, up to the next top-level key.
    Comments inside it are body too, and stay exactly where they are.
    """
    section_at = next(
        (i for i, line in enumerate(lines) if line.rstrip() == f"{section}:"), None
    )
    if section_at is None:
        return None, len(lines)
    for i in range(section_at + 1, len(lines)):
        line = lines[i]
        if line.strip() and not line[0].isspace():
            return section_at, i
    return section_at, len(lines)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigWriteError(f"could not read {path}: {exc}") from exc


def set_block(path: Path, section: str, key: str, block: dict[str, list[str]]) -> None:
    """Write ``section.key`` as a nested mapping of name -> list, replacing any existing one.

    This is the shape `model.roles` needs:

        model:
          roles:
            main:
              - lan/Qwen3.8-27B-NVFP4
              - lan39/Qwen3.8-27B-AWQ-INT4

    A block list rather than a flow one because a role chain is the thing an operator is
    most likely to reorder by hand, and reordering lines is easier than editing inside
    brackets.
    """
    if not path.exists():
        body = _render_block(key, block, "  ")
        atomic_write_bytes(path, f"{section}:\n{body}".encode())
        return

    original = _read(path)
    lines = original.splitlines()
    section_at, end = _locate(lines, section)

    if section_at is None:
        trailer = "" if original.endswith("\n") else "\n"
        body = _render_block(key, block, "  ")
        atomic_write_bytes(path, (original + f"{trailer}\n{section}:\n{body}").encode())
        return

    indent = _indent_of(lines, section_at, end)
    rendered = _render_block(key, block, indent).rstrip("\n").split("\n")

    pattern = re.compile(rf"^(\s+){re.escape(key)}\s*:\s*$")
    start = next((i for i in range(section_at + 1, end) if pattern.match(lines[i])), None)

    if start is None:
        insert_at = end
        while insert_at > section_at + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        lines[insert_at:insert_at] = rendered
    else:
        # Everything indented deeper than the key belongs to it. A blank line does not
        # end the block -- the next key at the key's own indentation does.
        key_indent = len(lines[start]) - len(lines[start].lstrip())
        stop = start + 1
        for i in range(start + 1, end):
            stripped = lines[i].strip()
            if stripped and (len(lines[i]) - len(lines[i].lstrip())) <= key_indent:
                break
            stop = i + 1
        while stop > start + 1 and not lines[stop - 1].strip():
            stop -= 1
        lines[start:stop] = rendered

    atomic_write_bytes(path, ("\n".join(lines) + "\n").encode())
    log.info("set %s.%s in %s", section, key, path)


def _render_block(key: str, block: dict[str, list[str]], indent: str) -> str:
    out = [f"{indent}{key}:"]
    for name, values in block.items():
        if not values:
            # A bare `name:` is YAML null, and `roles.name` must be a list: a config
            # written this way failed to load at all. Found by `ramp providers add
            # --role` on a fresh home, where the other two roles had no chain yet.
            out.append(f"{indent}{indent}{name}: []")
            continue
        out.append(f"{indent}{indent}{name}:")
        out.extend(f"{indent}{indent}{indent}- {_render(v)}" for v in values)
    return "\n".join(out) + "\n"


def merge_list(path: Path, key: str, entries: list[dict[str, Any]]) -> None:
    """Append mappings to a top-level list, skipping ones already there.

    Appends rather than rewrites: an operator's `providers` entries may carry an
    `api_key` or a `timeout` that a scan knows nothing about, and rewriting the list
    from what was discovered would silently drop them. Identity is the ``name`` or the
    ``url`` -- either one matching means the entry is already present.
    """
    if not entries:
        return

    original = _read(path) if path.exists() else ""
    lines = original.splitlines()
    section_at, end = _locate(lines, key)
    body = lines[section_at + 1 : end] if section_at is not None else []
    existing = "\n".join(body)

    fresh = []
    for entry in entries:
        if _already_listed(entry, existing):
            continue
        name = entry.get("name")
        if name is not None and _field_listed("name", name, existing):
            # The name is taken but the URL is not: this entry points somewhere else.
            # Skipping it silently is how a scan once wrote role refs against a
            # provider whose URL never landed in the file -- every session then
            # resolved those refs to the wrong port.
            raise ConfigWriteError(
                f"provider name {name!r} already names a different url in {path}; "
                f"rename one of them"
            )
        fresh.append(entry)
    if not fresh:
        log.info("no new %s entries for %s", key, path)
        return

    rendered = [
        "  - {" + ", ".join(f"{k}: {_render(v)}" for k, v in entry.items()) + "}"
        for entry in fresh
    ]

    if section_at is None:
        trailer = "" if not original or original.endswith("\n") else "\n"
        head = f"{trailer}\n{key}:\n" if original else f"{key}:\n"
        atomic_write_bytes(path, (original + head + "\n".join(rendered) + "\n").encode())
        return

    insert_at = end
    while insert_at > section_at + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines[insert_at:insert_at] = rendered
    atomic_write_bytes(path, ("\n".join(lines) + "\n").encode())
    log.info("added %d %s entries to %s", len(fresh), key, path)


def _already_listed(entry: dict[str, Any], body: str) -> bool:
    """Is this mapping already in the list?

    Identity is the **url** -- the same endpoint under an operator's own name is still
    the same endpoint. The name alone only counts when the entry carries no url; a name
    match with a *different* url is a conflict, and ``merge_list`` raises on it rather
    than treating the entry as present.
    """
    url = entry.get("url")
    if url is not None:
        return _field_listed("url", url, body)
    name = entry.get("name")
    return name is not None and _field_listed("name", name, body)


def _field_listed(field: str, value: Any, body: str) -> bool:
    """Does ``field: value`` appear in the section body, quoted or not?

    The quotes are the whole difficulty. `_render` quotes a url because it contains a
    colon, so the file says `url: "http://host:8000"` while the entry being merged holds
    the bare string -- and an exact-value match therefore never fires, re-adding an
    endpoint the operator had already named. Matching either form fixes it.
    """
    pattern = (
        rf"(?:^|[\s,{{]){re.escape(field)}\s*:\s*[\"\']?"
        rf"{re.escape(str(value))}[\"\']?\s*(?:$|[\s,}}])"
    )
    return re.search(pattern, body, re.MULTILINE) is not None


def _indent_of(lines: list[str], section_at: int, end: int) -> str:
    """Match the section's existing indentation rather than assuming two spaces."""
    for i in range(section_at + 1, end):
        stripped = lines[i].strip()
        if stripped and not stripped.startswith("#"):
            return lines[i][: len(lines[i]) - len(lines[i].lstrip())]
    return "  "
