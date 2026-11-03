"""Changing one setting without rewriting the file around it.

`waive config` has always been read-only, and settings were changed by hand. A toggle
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
``key_lines``    what removing a key would take out              (a preview)
``remove_key``   delete a key and its value from a section       (``model.default``)
``list_entry_lines``   what removing a list item would take out  (a preview)
``remove_list_entry``  delete one mapping from a top-level list  (a provider)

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

    found = _direct_child(lines, section_at, end, key)
    if found is not None:
        at, indent = found
        lines[at] = f"{indent}{rendered}"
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


def _indent_len(line: str) -> int:
    return len(line) - len(line.lstrip())


def _key_span(
    lines: list[str], section_at: int, end: int, key: str
) -> tuple[int, int] | None:
    """The half-open line range ``section.key`` occupies, comment block included.

    A key's value is not always one line -- `model.fallback_chain` is a list -- so the
    span runs to the first line indented no further than the key itself. A blank line
    belongs to the key only when indented content follows it; otherwise it is the
    separator before whatever comes next and must survive.

    The contiguous `#` block directly above at the same indent is part of the span,
    because it is what documents the key. Removing `model.default` and leaving "provider
    /model. The short name works" behind would be worse than leaving both.
    """
    found = _direct_child(lines, section_at, end, key)
    if found is None:
        return None
    at, indent_text = found
    indent = len(indent_text)

    stop = at + 1
    while stop < end:
        line = lines[stop]
        if not line.strip():
            following = next((j for j in range(stop + 1, end) if lines[j].strip()), None)
            if following is None or _indent_len(lines[following]) <= indent:
                break
            stop += 1
            continue
        if _indent_len(line) <= indent:
            break
        stop += 1

    start = at
    while (
        start - 1 > section_at
        and lines[start - 1].strip().startswith("#")
        and _indent_len(lines[start - 1]) == indent
    ):
        start -= 1
    return start, stop


def _drop_empty_section(lines: list[str], section: str) -> None:
    """Remove a section header whose body no longer holds anything, in place.

    A bare `model:` or `providers:` with no body reads as `None`, and both fields want a
    mapping or a list, so pydantic rejects the whole file: *"Input should be a valid
    dictionary"*. Removing the last thing inside a section therefore has to remove the
    section, or a tidy-up leaves a config that will not load at all -- much worse than
    whatever it was tidying. Found by pruning a two-provider file where both were
    silent: `providers:` emptied, then `model:` emptied behind it when its only child
    was the role tree.

    Comments in the body are left where they are. A comment is ignored by YAML at any
    indentation, so an orphaned one is untidy rather than broken, and deleting a note
    somebody wrote is the more expensive mistake.
    """
    section_at, end = _locate(lines, section)
    if section_at is None:
        return
    body = lines[section_at + 1 : end]
    if any(line.strip() and not line.strip().startswith("#") for line in body):
        return
    del lines[section_at]
    while section_at < len(lines) and not lines[section_at].strip():
        del lines[section_at]


def key_lines(path: Path, section: str, key: str) -> list[str]:
    """Exactly what `remove_key` would delete, without deleting it.

    Removal is the one operation here a user cannot eyeball afterwards -- the lines are
    gone -- so the caller shows this first and asks. Empty when the key is not there.
    """
    if not path.exists():
        return []
    lines = _read(path).splitlines()
    section_at, end = _locate(lines, section)
    if section_at is None:
        return []
    span = _key_span(lines, section_at, end, key)
    return [] if span is None else lines[span[0] : span[1]]


def remove_key(path: Path, section: str, key: str) -> bool:
    """Delete ``section.key`` and its value. Returns whether anything was removed.

    Absent is not an error: a migration that removes four keys should not fail on the
    three a given file never had. Everything outside the span survives byte-for-byte,
    which is the same contract the three writers above keep -- and the reason this is a
    line edit rather than a YAML round-trip.
    """
    if not path.exists():
        return False
    original = _read(path)
    lines = original.splitlines()
    section_at, end = _locate(lines, section)
    if section_at is None:
        return False
    span = _key_span(lines, section_at, end, key)
    if span is None:
        return False
    start, stop = span
    del lines[start:stop]
    _drop_empty_section(lines, section)
    trailer = "\n" if original.endswith("\n") else ""
    atomic_write_bytes(path, ("\n".join(lines) + trailer).encode())
    log.info("removed %s.%s from %s", section, key, path)
    return True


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
            # written this way failed to load at all. Found by `waive providers add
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


def _entry_spans(lines: list[str], section_at: int, end: int) -> list[tuple[int, int]]:
    """Each list item's half-open line range, in order.

    An item runs from its ``- `` line to the line before the next item at the same
    indent. Two styles have to be handled because both are in the wild: the flow
    mapping `merge_list` itself writes (``- {name: lan, url: "..."}``, one line) and the
    block form a hand-written config uses (``- name: lan`` followed by indented keys).
    Anything indented further than the dash belongs to the item, which covers both
    without knowing which it is looking at.

    The contiguous `#` block directly above an item goes with it, for the reason
    `_key_span` gives: a comment describing a provider that is no longer there is worse
    than leaving both.
    """
    starts: list[tuple[int, int]] = []
    for i in range(section_at + 1, end):
        stripped = lines[i].lstrip()
        if stripped.startswith("- "):
            starts.append((i, _indent_len(lines[i])))
    spans: list[tuple[int, int]] = []
    for position, (at, indent) in enumerate(starts):
        stop = starts[position + 1][0] if position + 1 < len(starts) else end
        while stop > at + 1 and not lines[stop - 1].strip():
            stop -= 1
        start = at
        while (
            start - 1 > section_at
            and lines[start - 1].strip().startswith("#")
            and _indent_len(lines[start - 1]) == indent
        ):
            start -= 1
        spans.append((start, stop))
    return spans


def _matching_span(
    lines: list[str], section_at: int, end: int, name: str | None, url: str | None
) -> tuple[int, int] | None:
    """The one item identified by ``url`` or ``name``, or None.

    Identity is the url first and the name second, exactly as `_already_listed` orders
    it -- removal and merge have to agree about what "the same entry" means, or an
    endpoint could be un-removable and re-addable at the same time.
    """
    for start, stop in _entry_spans(lines, section_at, end):
        body = "\n".join(lines[start:stop])
        if url is not None and _field_listed("url", url, body):
            return start, stop
        if url is None and name is not None and _field_listed("name", name, body):
            return start, stop
    return None


def list_entry_lines(
    path: Path, key: str, *, name: str | None = None, url: str | None = None
) -> list[str]:
    """Exactly what `remove_list_entry` would delete, without deleting it."""
    if not path.exists():
        return []
    lines = _read(path).splitlines()
    section_at, end = _locate(lines, key)
    if section_at is None:
        return []
    span = _matching_span(lines, section_at, end, name, url)
    return [] if span is None else lines[span[0] : span[1]]


def remove_list_entry(
    path: Path, key: str, *, name: str | None = None, url: str | None = None
) -> bool:
    """Remove one mapping from a top-level list. Returns whether anything was removed.

    The counterpart `merge_list` never had. Nothing here could delete anything, so a
    provider whose host had been switched off was permanent: `waive scan --save` only
    appends, and a real config accumulated three dead endpoints whose only remedy was
    hand-editing YAML.

    Not-found is a normal `False` rather than an error, so a prune removing several can
    report what it did without failing on a name that had already gone.
    """
    if name is None and url is None:
        raise ConfigWriteError("remove_list_entry needs a name or a url")
    if not path.exists():
        return False
    original = _read(path)
    lines = original.splitlines()
    section_at, end = _locate(lines, key)
    if section_at is None:
        return False
    span = _matching_span(lines, section_at, end, name, url)
    if span is None:
        return False
    start, stop = span
    del lines[start:stop]

    # Removing the last item takes the key with it -- see `_drop_empty_section`.
    _drop_empty_section(lines, key)

    trailer = "\n" if original.endswith("\n") else ""
    atomic_write_bytes(path, ("\n".join(lines) + trailer).encode())
    log.info("removed %s entry %s from %s", key, name or url, path)
    return True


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


def _direct_child(
    lines: list[str], section_at: int, end: int, key: str
) -> tuple[int, str] | None:
    """Where ``key`` sits as a *direct* child of the section, with its indent.

    The indent test is the whole point. Matching `^(\\s+)key\\s*:` anywhere in the body
    finds nested keys too, and `model.roles` has children named `subagent` and
    `mechanical` -- the very names `model.subagent` and `model.mechanical` use. Without
    this, `set_scalar(path, "model", "subagent", ...)` rewrote the `roles:` child and
    left `subagent: lan/x` standing above its own list items, which is not valid YAML;
    removing the same key deleted an entire role's chain. Measured by deleting two roles
    out of a real config.
    """
    body = len(_indent_of(lines, section_at, end))
    pattern = re.compile(rf"^(\s+){re.escape(key)}\s*:")
    for i in range(section_at + 1, end):
        match = pattern.match(lines[i])
        if match is not None and len(match.group(1)) == body:
            return i, match.group(1)
    return None


def _indent_of(lines: list[str], section_at: int, end: int) -> str:
    """Match the section's existing indentation rather than assuming two spaces."""
    for i in range(section_at + 1, end):
        stripped = lines[i].strip()
        if stripped and not stripped.startswith("#"):
            return lines[i][: len(lines[i]) - len(lines[i].lstrip())]
    return "  "
