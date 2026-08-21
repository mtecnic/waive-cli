#!/usr/bin/env python3
"""Report the same logic written twice in different files.

`deadcode.py` finds symbols nothing references. It cannot find a function copied into
four modules, which is the failure this repo has on record: `_release` was pasted into
four files while six other spawn sites had none, and the fix was one function in one
place. A gate that notices the copy is cheaper than noticing it again in a postmortem.

Two kinds of duplicate are reported.

**Constants** with one name and several definitions. `GIT_TIMEOUT` is currently defined
three times with two different values -- one name, so a reader assumes one policy.

**Functions** whose *shape* matches. Each body is normalised to its AST structure with
identifier and literal text elided, so two functions that differ only in naming still
collide. That deliberately over-reports: three-line delegating wrappers look alike
because they are alike. Hence `MIN_NODES`, and hence the contract below.

This is a heuristic, not a proof. Treat the output as a list to review, exactly as
`deadcode.py` says of its own.

Usage:  uv run python scripts/duplication.py [--min-nodes N] [--show]
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "ramp"
#: Skills ship their own scripts and are not part of the package's own logic.
SKIPPED = {PACKAGE / "skills"}

#: Below this many AST nodes a match means nothing: every two-line guard clause and
#: every `return self._x` accessor is shaped like every other one.
MIN_NODES = 28

#: Names that are module-local by convention. `DEFAULT_TIMEOUT` in `file/search.py` and
#: in `tool/hooks.py` are different subjects that share a generic word, and reporting
#: them teaches a reader to ignore the output. A name that denotes a *subject* --
#: `GIT_TIMEOUT` -- should have one home, because a reader seeing it twice assumes one
#: policy and there is currently no way to tell that they disagree.
GENERIC_PREFIXES = ("DEFAULT_", "MAX_", "MIN_", "FALLBACK_")
GENERIC_NAMES = frozenset({"ACTIONS", "RULES", "SCHEMA", "PATTERNS", "FIELDS", "ORDER"})

#: Shapes that are duplicated on purpose. Each entry needs a reason, because an
#: unexplained entry here is indistinguishable from a duplicate nobody fixed.
ALLOWED: dict[str, str] = {
    "CACHE_VERSION": "two independent caches version themselves separately",
}


def _is_generic(name: str) -> bool:
    return name.startswith(GENERIC_PREFIXES) or name in GENERIC_NAMES


def _display(path: Path) -> Path:
    """A repo-relative path where possible, the path itself otherwise.

    `relative_to` raises on anything outside the package, which is every path a caller
    passes in from elsewhere.
    """
    try:
        return path.relative_to(ROOT)
    except ValueError:
        return path


def _sources() -> list[Path]:
    return [
        path
        for path in sorted(PACKAGE.rglob("*.py"))
        if not any(parent in SKIPPED for parent in path.parents)
    ]


def _normalise(node: ast.AST) -> str:
    """The shape of a subtree: structure kept, names and literals elided.

    Docstrings are dropped with the rest of the constants, which is what makes this find
    a copy someone reworded.
    """
    parts: list[str] = []

    def walk(current: ast.AST) -> None:
        parts.append(type(current).__name__)
        for child in ast.iter_child_nodes(current):
            walk(child)

    walk(node)
    return ",".join(parts)


def _only_assigns(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    body = [n for n in node.body if not isinstance(n, ast.Expr)]
    return bool(body) and all(isinstance(n, ast.Assign | ast.AnnAssign) for n in body)


def _size(node: ast.AST) -> int:
    return sum(1 for _ in ast.walk(node))


def find_duplicate_functions(
    paths: list[Path], min_nodes: int
) -> dict[str, list[tuple[Path, int, str]]]:
    shapes: dict[str, list[tuple[Path, int, str]]] = defaultdict(list)
    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError) as exc:
            print(f"skipped {path}: {exc}", file=sys.stderr)
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            if _size(node) < min_nodes:
                continue
            # A constructor whose body only assigns its arguments has the same shape in
            # every codebase ever written. Matching one against another says nothing
            # about duplication, and reporting it teaches a reader to skim the output.
            if node.name == "__init__" and _only_assigns(node):
                continue
            shapes[_normalise(node)].append(
                (_display(path), node.lineno, node.name)
            )
    return {
        shape: sites
        for shape, sites in shapes.items()
        if len({site[0] for site in sites}) > 1 and shape not in ALLOWED
    }


def find_duplicate_constants(paths: list[Path]) -> dict[str, list[tuple[Path, int, str]]]:
    """Module-level UPPER_CASE assignments defined in more than one file."""
    defined: dict[str, list[tuple[Path, int, str]]] = defaultdict(list)
    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for node in tree.body:
            targets = (
                node.targets
                if isinstance(node, ast.Assign)
                else [node.target] if isinstance(node, ast.AnnAssign) else []
            )
            for target in targets:
                if not isinstance(target, ast.Name) or not target.id.isupper():
                    continue
                if _is_generic(target.id):
                    continue
                value = node.value
                rendered = ast.unparse(value) if value is not None else "?"
                defined[target.id].append((_display(path), node.lineno, rendered))
    return {
        name: sites
        for name, sites in defined.items()
        if len(sites) > 1 and name not in ALLOWED
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--min-nodes", type=int, default=MIN_NODES)
    parser.add_argument(
        "--show", action="store_true", help="print the normalised shape of each match"
    )
    args = parser.parse_args()

    paths = _sources()
    constants = find_duplicate_constants(paths)
    functions = find_duplicate_functions(paths, args.min_nodes)

    if constants:
        print("Constants defined in more than one file:\n")
        for name, sites in sorted(constants.items()):
            values = {value for _, _, value in sites}
            note = "" if len(values) == 1 else "   <-- and they disagree"
            print(f"  {name}{note}")
            for path, line, value in sites:
                print(f"      {path}:{line}  = {value}")
            print()

    if functions:
        print("Functions with the same shape in different files:\n")
        for shape, sites in sorted(functions.items(), key=lambda item: -len(item[1])):
            names = ", ".join(sorted({name for _, _, name in sites}))
            print(f"  {names}")
            for path, line, name in sites:
                print(f"      {path}:{line}  {name}")
            if args.show:
                print(f"      shape: {shape[:160]}")
            print()

    total = len(constants) + len(functions)
    if not total:
        print("No cross-file duplication found.")
        return 0
    print(
        f"{total} duplicate group(s). This is a heuristic: review each, and record a "
        "deliberate one in ALLOWED with its reason."
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
