"""Attaching images to a turn.

The model behind ramp is multimodal -- verified against the LAN endpoint, which named
the colour of a test PNG -- and the transport already allows it: `ChatRequest.messages`
is `list[dict[str, Any]]` and goes straight to httpx, so a message whose `content` is a
list of parts ships today.

What does *not* work is putting that list in the database. `messages.content` is a TEXT
column bound directly as a SQL parameter, so a list raises `InterfaceError`; and
`messages_fts` is an external-content FTS5 table whose triggers index `content`, so a
base64 blob would be full-text indexed as garbage and bloat `session_search`.

So the transcript stores a **marker line naming a path**, and the parts list is built at
send time. Three things fall out of that, all of them wanted:

- History still round-trips through SQLite as plain text, and compaction -- which reads
  `message.content` as a string -- keeps working untouched.
- The marker is legible in the transcript. You can see what was attached.
- Because the loop re-reads history from the store on every iteration, the image
  re-attaches for the whole turn without anything having to remember it.
"""

from __future__ import annotations

import base64
import re
from collections import OrderedDict
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any

from ramp.util.log import get_logger

log = get_logger(__name__)

# Written by reference expansion, read here. Deliberately explicit rather than scanning
# prose for anything path-shaped: a message that merely *mentions* a png should not
# silently ship one.
MARKER = re.compile(r"^\[image: (?P<path>.+)\]$", re.MULTILINE)

SUFFIXES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

# Base64 inflates by about a third, and the endpoint has a request size limit well below
# what a screen recording frame dump would produce.
MAX_BYTES = 8 * 1024 * 1024

# How many images one request may carry.
#
# Two is **measured, not chosen**. Against the primary vLLM box (Qwen3.8-27B-NVFP4,
# vLLM 0.27.1), three 1280x720 images in one request answer:
#
#     HTTP 400: Failed to apply Qwen3VLProcessor on data={'text':
#     '<|vision_start|><|image_pad|><|vision_end|>' x3, images: [1280x720 x3]}
#
# while two answer normally. Three is not "a lot" -- it is over the line. That is
# exactly how a real turn died: three screenshot markers were live at once, the primary
# endpoint 400'd, the 64k fallback overflowed on the same history, and the user asked
# "main is down?".
#
# Raising this needs a re-measurement against the endpoint, not an opinion. The model
# does not want a gallery anyway: it wants what it just looked at, and the one before it
# to compare against.
MAX_ATTACHED = 2

# Keyed by (path, mtime_ns, size) so an edited image re-encodes and an unchanged one is
# encoded once per process rather than once per loop iteration.
#
# Bounded, and small. Entries are up to MAX_BYTES before base64 and about a third larger
# after, so an unbounded cache is roughly 11 MB per distinct screenshot held for the life
# of the process -- and a session that screenshots in a loop is exactly the one that hits
# it. Four is more than MAX_ATTACHED needs and keeps the cost under ~45 MB in the worst
# case; the eviction is oldest-first because a screenshot is rarely wanted twice.
CACHE_ENTRIES = 4
_cache: OrderedDict[tuple[str, int, int], str] = OrderedDict()


def _remember(key: tuple[str, int, int], value: str) -> None:
    _cache[key] = value
    _cache.move_to_end(key)
    while len(_cache) > CACHE_ENTRIES:
        _cache.popitem(last=False)


def is_image(path: Path) -> bool:
    return path.suffix.lower() in SUFFIXES


def _within(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return any(resolved.is_relative_to(root) for root in roots)


def marker_for(path: Path) -> str:
    """The line that carries an attachment through the database."""
    return f"[image: {path}]"


def _data_url(path: Path) -> str | None:
    try:
        stat = path.stat()
    except OSError as exc:
        log.warning("could not stat image %s: %s", path, exc)
        return None

    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if (hit := _cache.get(key)) is not None:
        return hit

    if stat.st_size > MAX_BYTES:
        log.warning("image %s is %d bytes, over the %d cap", path, stat.st_size, MAX_BYTES)
        return None

    try:
        raw = path.read_bytes()
    except OSError as exc:
        log.warning("could not read image %s: %s", path, exc)
        return None

    mime = SUFFIXES.get(path.suffix.lower(), "image/png")
    url = f"data:{mime};base64,{base64.b64encode(raw).decode()}"
    _remember(key, url)
    return url


def _turn_start(rendered: list[dict[str, Any]]) -> int:
    """Index of the last user message -- where the current turn begins.

    Everything after it is this turn's work: the prompt, the tool calls it caused, and
    the screenshots they produced. Markers before it belong to a turn that is already
    answered, and re-sending them costs a full image on every request for the rest of
    the session.
    """
    start = 0
    for index, message in enumerate(rendered):
        if message.get("role") == "user":
            start = index
    return start


def _eligible(
    message: dict[str, Any], path: Path, roots: list[Path], trusted: frozenset[str]
) -> bool:
    """Whether this marker is ours to attach at all -- before any budget is applied.

    A tool marker attaches when the path is inside ramp's own output roots (browser
    screenshots) OR when a tool vouched for exactly this path via `ToolResult.images`
    this session. Both are ramp-authored facts; a marker that merely appears in file
    content is neither and stays text.
    """
    if message.get("role") != "tool":
        return True
    if _within(path, roots):
        return True
    try:
        return str(path.resolve()) in trusted
    except OSError:
        return False


def attach(
    rendered: list[dict[str, Any]],
    trusted_roots: Sequence[Path] = (),
    trusted_paths: Collection[str] = (),
    max_images: int = MAX_ATTACHED,
) -> tuple[list[dict[str, Any]], int]:
    """Turn marker lines into image parts, in place of the messages that carry them.

    Returns the messages and how many images were attached, so the caller knows whether
    this is a vision turn -- which matters, because a reasoning model asked to look at a
    picture will spend its whole budget thinking and return no content unless thinking is
    turned off.

    **Only this turn's images, and at most ``max_images`` of them.** Attaching every
    marker in history is what this did first, and it is unbounded: each screenshot rides
    along on every subsequent request until the context dies. A dropped marker is
    replaced by a line saying it was dropped, so the model knows why it cannot see the
    picture instead of describing one it never received.

    A message whose image cannot be read keeps its marker text and is sent as-is: the
    model then sees that something was meant to be attached and can say so.

    **Tool output is trusted only inside ``trusted_roots``.** A user message may attach
    anything -- the user typed the `@`. A tool message is different: `read_file` returns
    file *contents*, and a file containing the line ``[image: /somewhere/else.png]``
    would otherwise make ramp read that path and ship it to the endpoint on the author's
    behalf. Only ramp's own output directories are listed, so `browser screenshot` works
    and a planted marker does not.
    """
    roots = [root.resolve() for root in trusted_roots]
    trusted = frozenset(trusted_paths)
    start = _turn_start(rendered)

    # Which markers survive the budget. Walked newest-first so the most recent capture
    # wins, and one path is only ever sent once -- a screenshot tool that overwrites in
    # place would otherwise spend the whole budget on copies of one picture.
    keep: set[tuple[int, int]] = set()
    seen: set[str] = set()
    candidates: list[tuple[int, int, Path]] = []
    for index in range(start, len(rendered)):
        message = rendered[index]
        content = message.get("content")
        if message.get("role") not in ("user", "tool") or not isinstance(content, str):
            continue
        for ordinal, match in enumerate(MARKER.finditer(content)):
            path = Path(match.group("path"))
            if _eligible(message, path, roots, trusted):
                candidates.append((index, ordinal, path))

    for index, ordinal, path in reversed(candidates):
        if len(keep) >= max_images:
            break
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if key in seen:
            continue
        seen.add(key)
        keep.add((index, ordinal))

    attached = 0
    out: list[dict[str, Any]] = []

    for index, message in enumerate(rendered):
        content = message.get("content")
        role = message.get("role")
        if role not in ("user", "tool") or not isinstance(content, str):
            out.append(message)
            continue

        matches = list(MARKER.finditer(content))
        if not matches:
            out.append(message)
            continue

        parts: list[dict[str, Any]] = []
        pieces: list[str] = []
        cursor = 0

        for ordinal, match in enumerate(matches):
            pieces.append(content[cursor : match.start()])
            cursor = match.end()

            path = Path(match.group("path"))
            if not _eligible(message, path, roots, trusted):
                # Not ours to read. Left as text so it is visible in the transcript.
                log.warning("ignoring image marker from tool output: %s", path)
                pieces.append(match.group(0))
                continue

            if (index, ordinal) not in keep:
                # Deliberately says nothing about *why*. The reason used to be
                # "superseded by a newer one" or "from an earlier turn" depending on
                # which side of the current turn boundary this marker fell -- and that
                # boundary moves every turn, so the text of an *old* message changed
                # from one request to the next. Rewriting history early in the message
                # list is the worst thing you can do to a prompt cache, and neither
                # wording told the model anything it could act on. This one does.
                pieces.append(f"[image: {path} -- not attached; read_file it to see it]")
                continue

            url = _data_url(path)
            if url is None:
                # Left as-is, so the model can see something was meant to be attached
                # and say so rather than confidently answering about a picture it never
                # received.
                pieces.append(match.group(0))
                continue

            parts.append({"type": "image_url", "image_url": {"url": url}})
            # A note rather than nothing. Stripped entirely, the model sees the image
            # but has no idea it is the `@shot.png` the user asked about -- observed
            # live, where it described a screenshot accurately and then apologised for
            # having been unable to open it.
            pieces.append(f"[the image {path.name} is attached to this message]")

        pieces.append(content[cursor:])
        text = "".join(pieces).strip()
        attached += len(parts)

        if not parts:
            # The text may still have changed -- a dropped marker becomes a note -- so
            # the message is rebuilt rather than passed through.
            out.append({**message, "content": text} if text != content else message)
            continue
        out.append(
            {
                **message,
                "content": [{"type": "text", "text": text or "Look at this image."}, *parts],
            }
        )

    return out, attached
