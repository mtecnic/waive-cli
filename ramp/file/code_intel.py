"""Python code intelligence: definition, references, rename, via jedi.

Capability gap #5 said "no code intelligence (LSP, rename, find-references)". An LSP
client was the obvious shape and the wrong one for this machine: no language server is
installed here (no pyright, no typescript-language-server), and a tool whose first
answer is "install a server" is a tool the model reads about and cannot use. jedi is a
library, ships with ramp, and answers the three questions that matter without a
process to manage. TypeScript stays with `diagnostics`/ripgrep; this module is Python
only and says so rather than pretending.

Everything here is synchronous and CPU-bound (jedi parses), so the tool calls it via
``asyncio.to_thread``. Positions follow jedi: lines 1-based, columns 0-based — callers
address a symbol by *name on a line* and `resolve_column` turns that into a column, so
the model never has to count characters.

Rename returns proposed new file contents and touches nothing: the tool owns writing,
because writing has obligations (TextForm, atomic writes, workspace containment) that
belong with the other writers, not in an analysis module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

#: References listed before eliding. A symbol with more sites than this needs a
#: different question, not a longer list.
MAX_REFERENCES = 200


class CodeIntelError(Exception):
    """A question jedi could not answer, in model-facing words."""


@dataclass(slots=True)
class Location:
    """One place a symbol lives: real file line, 0-based column, the line's text."""

    path: Path
    line: int
    column: int
    code: str


def resolve_column(text: str, line: int, symbol: str) -> int:
    """The 0-based column of ``symbol`` on 1-based ``line``, or raise.

    Word-boundary matched, so asking for ``run`` on a line containing ``rerun`` fails
    loudly instead of resolving somewhere surprising. The first occurrence wins; for
    definition/references/rename any occurrence of the same name resolves to the same
    symbol, so "first" is not a guess.
    """
    lines = text.split("\n")
    if not 1 <= line <= len(lines):
        raise CodeIntelError(f"line {line} is past the end of the file ({len(lines)} lines)")
    content = lines[line - 1]
    match = re.search(rf"(?<![\w]){re.escape(symbol)}(?![\w])", content)
    if match is None:
        shown = content.strip() or "(blank line)"
        raise CodeIntelError(f"{symbol!r} does not appear on line {line}: {shown}")
    return match.start()


def _script(path: Path, project_root: Path):  # type: ignore[no-untyped-def]
    try:
        import jedi
    except ImportError as exc:
        # jedi IS a pinned dependency, but an editable `uv tool install` keeps the
        # dependency set it was installed with -- the exact trap util/install.py
        # documents -- so the remedy is computed, not assumed.
        from ramp.util import install

        raise CodeIntelError(install.missing("jedi", "code_intel")) from exc

    return jedi.Script(path=path, project=jedi.Project(project_root))


def _location(name) -> Location | None:  # type: ignore[no-untyped-def]
    # Builtins and compiled modules have no file to point at; skip rather than
    # rendering a path of None.
    if name.module_path is None or name.line is None:
        return None
    try:
        code = name.get_line_code().rstrip("\n")
    except Exception:
        code = ""
    return Location(
        path=Path(name.module_path), line=name.line, column=name.column or 0, code=code
    )


def definitions(project_root: Path, path: Path, line: int, column: int) -> list[Location]:
    script = _script(path, project_root)
    names = script.goto(line, column, follow_imports=True)
    return [loc for name in names if (loc := _location(name)) is not None]


def references(project_root: Path, path: Path, line: int, column: int) -> list[Location]:
    script = _script(path, project_root)
    names = script.get_references(line, column)
    return [loc for name in names if (loc := _location(name)) is not None]


def hover(project_root: Path, path: Path, line: int, column: int) -> str:
    """The signature and docstring jedi knows for the name at this position."""
    script = _script(path, project_root)
    parts: list[str] = []
    for name in script.help(line, column)[:3]:
        signature = ", ".join(s.to_string() for s in name.get_signatures()) if name.type in ("function", "class") else ""
        head = signature or f"{name.type} {name.full_name or name.name}"
        doc = name.docstring(raw=True).strip()
        parts.append(head + (f"\n\n{doc}" if doc else ""))
    return "\n\n---\n\n".join(parts)


def symbols(project_root: Path, path: Path) -> list[tuple[str, str, int]]:
    """The file's definitions, nested names dotted: (name, kind, line)."""
    script = _script(path, project_root)
    out: list[tuple[str, str, int]] = []
    for name in script.get_names(all_scopes=True, definitions=True):
        if name.type not in ("class", "function", "module", "statement") or name.line is None:
            continue
        if name.type == "statement" and name.parent().type != "module":
            continue
        parent = name.parent()
        prefix = f"{parent.name}." if parent is not None and parent.type == "class" else ""
        out.append((prefix + name.name, {"statement": "variable"}.get(name.type, name.type), name.line))
    return out


@dataclass(slots=True)
class RenameProposal:
    """New content per file, plus the diff for the humans."""

    new_contents: dict[Path, str]
    diff: str


def rename(
    project_root: Path, path: Path, line: int, column: int, new_name: str
) -> RenameProposal:
    if not re.fullmatch(r"[A-Za-z_]\w*", new_name):
        raise CodeIntelError(f"{new_name!r} is not a valid Python identifier")
    script = _script(path, project_root)
    try:
        refactoring = script.rename(line, column, new_name=new_name)
    except Exception as exc:  # jedi raises RefactoringError and friends
        raise CodeIntelError(f"rename failed: {exc}") from exc
    changed = {
        Path(file_path): changed_file.get_new_code()
        for file_path, changed_file in refactoring.get_changed_files().items()
    }
    if not changed:
        raise CodeIntelError("rename found nothing to change")
    return RenameProposal(new_contents=changed, diff=refactoring.get_diff())
