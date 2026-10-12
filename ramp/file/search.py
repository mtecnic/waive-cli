"""Ripgrep-backed content and filename search (ARCH.md §6).

ripgrep is a hard dependency of the design and is present on this machine (14.1.0 with
PCRE2+JIT). ``fd`` is deliberately not used -- it is absent here, and ``rg --files``
covers filename search adequately.

ripgrep bounds the matches in each file (`--max-count` is per file); the total across
files is cut after parsing, in `_parse_json_output`. The length of a line is bounded by
neither: ripgrep ignores `--max-columns` under `--json`, which this always passes, so a
match in a minified bundle arrived whole -- one 633,007-character line of three.js, six
times. `_render_body` clips every line it prints with `skeleton.clip_line`, the rule
`read_file` uses, and leaves line numbers alone.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from ramp.error.types import ToolError, ToolErrorKind
from ramp.file.skeleton import clip_line
from ramp.util import install
from ramp.util.fs import relative_to_root
from ramp.util.log import get_logger
from ramp.util.proc import release

log = get_logger(__name__)

RG = "rg"
DEFAULT_TIMEOUT = 30.0


class OutputMode(StrEnum):
    CONTENT = "content"
    FILES = "files"
    COUNT = "count"


@dataclass(slots=True)
class Match:
    path: str
    line_number: int
    line: str
    before: list[str] = field(default_factory=list)
    after: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SearchOutcome:
    matches: list[Match] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    truncated: bool = False
    total_found: int = 0
    #: The pattern did not parse as a regex and was retried as a literal string.
    #: Rendered as a note: silently changing the semantics would leave the model
    #: believing its regex worked.
    literal_fallback: bool = False


def ripgrep_available() -> bool:
    return shutil.which(RG) is not None


async def search_content(
    pattern: str,
    root: Path,
    *,
    glob: str | None = None,
    mode: OutputMode = OutputMode.CONTENT,
    limit: int = 100,
    context: int = 0,
    case_insensitive: bool = False,
    fixed_string: bool = False,
    include_hidden: bool = False,
    extra_globs: Sequence[str] = (),
    timeout: float = DEFAULT_TIMEOUT,
) -> SearchOutcome:
    """Run ripgrep and parse its JSON output.

    ``extra_globs`` are appended *after* the caller's glob: later globs win in
    ripgrep, and these carry the protected-path exclusions that must.
    """
    if not ripgrep_available():
        raise ToolError(
            ToolErrorKind.SERVICE_UNAVAILABLE,
            install.missing_program(RG, "search_files"),
        )

    # No `--max-columns`: under `--json` ripgrep ignores it (measured, 14.1.0). Long
    # lines are clipped where they are rendered, in `_render_body`.
    args = [RG, "--json", "--no-messages"]
    if case_insensitive:
        args.append("-i")
    if fixed_string:
        args.append("-F")
    if include_hidden:
        args.append("--hidden")
    if glob:
        args.extend(["--glob", glob])
    for extra in extra_globs:
        args.extend(["--glob", extra])
    if context and mode is OutputMode.CONTENT:
        args.extend(["--context", str(context)])
    # One extra so we can tell "exactly at the limit" from "more than the limit".
    args.extend(["--max-count", str(limit + 1) if mode is OutputMode.CONTENT else "1000"])
    args.extend(["--", pattern, str(root)])

    try:
        stdout = await _run(args, timeout)
    except ToolError as exc:
        # A pattern that does not parse as a regex is nearly always a literal snippet
        # pasted whole -- `export type { GameState` was the live case, braces and all.
        # Retrying as a fixed string answers the question actually being asked and
        # saves the round trip; the outcome carries a flag so the result SAYS the
        # semantics changed rather than quietly pretending the regex worked. The retry
        # keeps `extra_globs`: they are the secret exclusions, and without them a
        # pattern that failed to parse searched `id_rsa` and returned its lines.
        if fixed_string or "regex parse error" not in str(exc):
            raise
        literal = await search_content(
            pattern,
            root,
            glob=glob,
            mode=mode,
            limit=limit,
            context=context,
            case_insensitive=case_insensitive,
            fixed_string=True,
            include_hidden=include_hidden,
            extra_globs=extra_globs,
            timeout=timeout,
        )
        literal.literal_fallback = True
        return literal
    return _parse_json_output(stdout, root, mode, limit, context)


async def search_files(
    name_glob: str,
    root: Path,
    *,
    limit: int = 200,
    include_hidden: bool = False,
    extra_globs: Sequence[str] = (),
    timeout: float = DEFAULT_TIMEOUT,
) -> SearchOutcome:
    """List files whose *name* matches a glob, using ``rg --files``."""
    if not ripgrep_available():
        raise ToolError(
            ToolErrorKind.SERVICE_UNAVAILABLE,
            install.missing_program(RG, "search_files"),
        )

    args = [RG, "--files", "--no-messages"]
    if include_hidden:
        args.append("--hidden")
    args.extend(["--glob", name_glob])
    for extra in extra_globs:
        args.extend(["--glob", extra])
    args.extend(["--", str(root)])

    stdout = await _run(args, timeout)
    paths = [line for line in stdout.splitlines() if line]
    relative = [relative_to_root(Path(p), root) for p in paths]

    return SearchOutcome(
        files=relative[:limit],
        truncated=len(relative) > limit,
        total_found=len(relative),
    )


async def _run(args: list[str], timeout: float) -> str:
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise ToolError(
            ToolErrorKind.EXECUTION_ERROR, f"could not run ripgrep: {exc}", source=exc
        ) from exc

    try:
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise ToolError(
                ToolErrorKind.TIMEOUT, f"search timed out after {timeout:.0f}s"
            ) from None

        # rg exits 1 for "no matches", a normal result rather than a failure.
        if process.returncode not in (0, 1):
            detail = stderr.decode("utf-8", "replace").strip()[:300]
            raise ToolError(ToolErrorKind.EXECUTION_ERROR, f"ripgrep failed: {detail}")

        return stdout.decode("utf-8", "replace")
    finally:
        release(process)


def _parse_json_output(
    stdout: str, root: Path, mode: OutputMode, limit: int, context: int
) -> SearchOutcome:
    outcome = SearchOutcome()
    pending_before: list[str] = []
    last_match: Match | None = None

    for line in stdout.splitlines():
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        kind = event.get("type")
        data = event.get("data", {})

        if kind == "match":
            path = relative_to_root(Path(_text_of(data.get("path"))), root)
            outcome.total_found += 1

            if mode is OutputMode.FILES:
                if path not in outcome.files:
                    outcome.files.append(path)
                continue
            if mode is OutputMode.COUNT:
                outcome.counts[path] = outcome.counts.get(path, 0) + 1
                continue

            if len(outcome.matches) >= limit:
                outcome.truncated = True
                continue

            last_match = Match(
                path=path,
                line_number=int(data.get("line_number") or 0),
                line=_text_of(data.get("lines")).rstrip("\n"),
                before=pending_before[-context:] if context else [],
            )
            outcome.matches.append(last_match)
            pending_before = []

        elif kind == "context" and mode is OutputMode.CONTENT and context:
            text = _text_of(data.get("lines")).rstrip("\n")
            if last_match is not None and len(last_match.after) < context:
                last_match.after.append(text)
            else:
                pending_before.append(text)
                pending_before = pending_before[-context:]

    if mode is OutputMode.FILES:
        outcome.truncated = len(outcome.files) > limit
        outcome.files = outcome.files[:limit]

    return outcome


def _text_of(node: object) -> str:
    """ripgrep reports either ``{"text": ...}`` or ``{"bytes": <base64>}``."""
    if isinstance(node, dict):
        if isinstance(node.get("text"), str):
            return node["text"]
        if isinstance(node.get("bytes"), str):
            import base64

            return base64.b64decode(node["bytes"]).decode("utf-8", "replace")
    return str(node) if node is not None else ""


def render(outcome: SearchOutcome, mode: OutputMode) -> str:
    """Format a search result for the model."""
    note = (
        "[the pattern did not parse as a regex, so this searched for it as a "
        "literal string]\n"
        if outcome.literal_fallback
        else ""
    )
    return note + _render_body(outcome, mode)


def _render_body(outcome: SearchOutcome, mode: OutputMode) -> str:
    if mode is OutputMode.FILES:
        if not outcome.files:
            return "[no matching files]"
        body = "\n".join(outcome.files)
        if outcome.truncated:
            body += f"\n\n[showing {len(outcome.files)} of {outcome.total_found} files]"
        return body

    if mode is OutputMode.COUNT:
        if not outcome.counts:
            return "[no matches]"
        return "\n".join(
            f"{count:6d}  {path}"
            for path, count in sorted(outcome.counts.items(), key=lambda kv: -kv[1])
        )

    if not outcome.matches:
        return "[no matches]"

    lines: list[str] = []
    current: str | None = None
    for match in outcome.matches:
        if match.path != current:
            if current is not None:
                lines.append("")
            lines.append(f"{match.path}:")
            current = match.path
        for text in match.before:
            lines.append(f"       {clip_line(text)}")
        lines.append(f"{match.line_number:6d}:{clip_line(match.line)}")
        for text in match.after:
            lines.append(f"       {clip_line(text)}")

    if outcome.truncated:
        lines.append("")
        lines.append(
            f"[showing {len(outcome.matches)} of {outcome.total_found} matches; "
            "narrow the pattern or add a glob]"
        )
    return "\n".join(lines)
