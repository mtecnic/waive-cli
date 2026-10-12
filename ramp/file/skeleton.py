"""Source-aware rendering for files too big to show whole.

`output_store` samples head and tail, and says in its own docstring that this is the
right sample for a log and the wrong one for source, where the middle is the code. This
module is that wart's owner. A big Python file is rendered as its *shape*: every
signature, the opening and closing lines of every body, and an elision marker naming
exactly which lines were skipped -- with **true file line numbers throughout**, so a
number the skeleton prints is a number `read_file(offset=...)` and `patch` can use
directly. The middle of the file stays locatable; only its bytes are deferred.

No cache, deliberately: one `ast.parse` per oversized default read is milliseconds and
per-turn rare. If a cache is ever added it must be fingerprint-checked (`st_mtime_ns`,
`st_size`) *before* parsing, per invariant 8 -- and its fingerprint helper shared with
the registry's, not copied, or `scripts/duplication.py` goes red.
"""

from __future__ import annotations

import ast

#: Body lines kept at the start and end of each def. Three at the start captures the
#: docstring opening; two at the end captures the return.
FIRST_LINES = 3
LAST_LINES = 2

#: Runs of top-level non-def lines (imports, constants, comments between defs) shorter
#: than this print whole; longer runs are bookended like a body.
GAP_KEEP = 6

MAX_LINE_CHARS = 2000


def clip_line(text: str) -> str:
    """One line of a file as the model sees it: cut at `MAX_LINE_CHARS`, saying how long
    it really was.

    The one rule for every place a file's line reaches the model -- `read_file`, the
    skeleton, `search_files` and spill previews -- because one line is the whole
    failure: a 633,007-character line of minified three.js, matched by a search, put
    8,300 characters of noise into context six times.
    """
    if len(text) <= MAX_LINE_CHARS:
        return text
    return f"{text[:MAX_LINE_CHARS]}… [line truncated, {len(text)} chars]"


def number_line(number: int, text: str) -> str:
    """One rendered source line, numbered the way `read_file` numbers them.

    Shared by `read_file` and the skeleton so the two can never disagree about what a
    line number looks like -- the skeleton's whole promise is that its numbers are the
    same numbers a follow-up read will use.
    """
    return f"{number:6d}\t{clip_line(text)}"


def render_skeleton(
    text: str, *, first: int = FIRST_LINES, last: int = LAST_LINES
) -> str | None:
    """The file's shape, or None when it does not parse.

    None rather than raising: a `.py` file that is really a template falls back to the
    ordinary paginated read silently -- a skeleton is an optimisation, never a gate.
    """
    try:
        module = ast.parse(text)
    except (SyntaxError, ValueError):
        return None

    lines = text.split("\n")
    if lines and lines[-1] == "" and text.endswith("\n"):
        lines.pop()

    out: list[str] = []
    cursor = 1  # next unrendered line, 1-indexed

    def emit(start: int, end: int) -> None:
        for n in range(start, end + 1):
            out.append(number_line(n, lines[n - 1]))

    def elide(start: int, end: int) -> None:
        count = end - start + 1
        if count <= 0:
            return
        out.append(f"        ... ({count} lines: {start}-{end}) ...")

    def gap(start: int, end: int) -> None:
        """Lines between definitions: short runs whole, long runs bookended."""
        count = end - start + 1
        if count <= 0:
            return
        if count <= GAP_KEEP:
            emit(start, end)
            return
        emit(start, start + 1)
        elide(start + 2, end - 1)
        emit(end, end)

    def render_def(node: ast.AST, depth: int) -> None:
        assert isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
        top = min(
            [node.lineno, *(d.lineno for d in node.decorator_list)]
        )
        body_start = node.body[0].lineno
        body_end = node.end_lineno or body_start

        # Signature block: decorators through the line before the body. A one-liner
        # (`def f(): return 1`) has body on the def line; print it whole, no elision.
        if body_start <= top:
            emit(top, body_end)
            return
        emit(top, body_start - 1)

        if isinstance(node, ast.ClassDef) and depth == 0:
            # One level of recursion: fields print, methods skeletonise. Below that,
            # a nested def is just lines inside its parent's body.
            inner = body_start
            for item in node.body:
                item_top = min(
                    [item.lineno, *(d.lineno for d in getattr(item, "decorator_list", []))]
                )
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                    gap(inner, item_top - 1)
                    render_def(item, depth + 1)
                    inner = (item.end_lineno or item_top) + 1
            gap(inner, body_end)
            return

        body_lines = body_end - body_start + 1
        if body_lines <= first + last:
            emit(body_start, body_end)
            return
        emit(body_start, body_start + first - 1)
        elide(body_start + first, body_end - last)
        emit(body_end - last + 1, body_end)

    for node in module.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            top = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            gap(cursor, top - 1)
            render_def(node, 0)
            cursor = (node.end_lineno or node.lineno) + 1
    gap(cursor, len(lines))

    return "\n".join(out)
