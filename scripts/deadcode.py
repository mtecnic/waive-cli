#!/usr/bin/env python3
"""Report symbols defined in ramp/ that nothing references.

Enforces the rule that zero-call-site code is deleted rather than committed. The
previous implementation of this project accumulated ~2,000 unreachable lines --
whole modules with an API, a table and a test, wired to nothing.

This is a heuristic, not a proof: it counts textual references outside the defining
file. Names re-exported from __init__ or reached only via getattr will read as dead,
so treat output as a list to review, not a list to delete blindly.

Usage:  uv run python scripts/deadcode.py [--include-private]
"""

from __future__ import annotations

import argparse
import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "ramp"
SKILLS_DIR = PACKAGE / "skills"

# Names that are referenced by protocol rather than by direct call.
EXEMPT_PREFIXES = ("_", "test_")
EXEMPT_NAMES = {"main", "app", "__init__"}


# Decorators that register a function as an entry point. Such functions are reachable
# without any textual call site, so counting references would report every CLI command
# as dead.
REGISTERING_DECORATORS = ("command", "callback", "task", "hookimpl", "fixture")


def _is_registered(node: ast.AST) -> bool:
    for decorator in getattr(node, "decorator_list", []):
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        name = getattr(target, "attr", None) or getattr(target, "id", None)
        if name in REGISTERING_DECORATORS:
            return True
    return False


def defined_symbols(path: Path) -> list[tuple[str, int]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return []

    found: list[tuple[str, int]] = []
    for node in tree.body:  # module level only
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if _is_registered(node):
                continue
            found.append((node.name, node.lineno))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.isupper():
                    found.append((target.id, node.lineno))
    return found


def reference_count(name: str, defined_in: Path, def_line: int) -> tuple[int, int]:
    """Count references to ``name``, excluding its own definition line.

    Returns ``(external, internal)``. A constant used only inside its defining file is
    perfectly legitimate; a symbol with zero references anywhere is not.
    """
    result = subprocess.run(
        ["rg", "--no-heading", "--line-number", "-w", name, "ramp", "tests", "scripts"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if result.returncode not in (0, 1):
        return (1, 0)  # rg failed; assume referenced rather than emit a false positive

    relative = str(defined_in.relative_to(ROOT))
    external = internal = 0
    for line in result.stdout.splitlines():
        parts = line.split(":", 2)
        if len(parts) < 2:
            continue
        file_part, line_no = parts[0], parts[1]
        if file_part != relative:
            external += 1
        elif line_no.isdigit() and int(line_no) != def_line:
            internal += 1
    return (external, internal)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--include-private", action="store_true")
    args = parser.parse_args()

    dead: list[str] = []
    internal_only: list[str] = []

    for path in sorted(PACKAGE.rglob("*.py")):
        # Skills ship scripts from other projects. An unused helper in one of those is
        # upstream's business, not evidence of speculative code here.
        if SKILLS_DIR in path.parents:
            continue
        if path.name == "__init__.py":
            continue
        for name, lineno in defined_symbols(path):
            if name in EXEMPT_NAMES:
                continue
            if not args.include_private and name.startswith(EXEMPT_PREFIXES):
                continue

            external, internal = reference_count(name, path, lineno)
            location = f"{path.relative_to(ROOT)}:{lineno}  {name}"
            if external == 0 and internal == 0:
                dead.append(location)
            elif external == 0 and name[0].isupper() and not name.isupper():
                # A class used only by its own module is worth a second look.
                internal_only.append(location)

    if internal_only:
        print(f"{len(internal_only)} type(s) used only within their own module:\n")
        for entry in internal_only:
            print(f"  {entry}")
        print()

    if dead:
        print(f"{len(dead)} symbol(s) with NO references anywhere:\n")
        for entry in dead:
            print(f"  {entry}")
        print("\nDelete each, or wire it up. Speculative code does not get committed.")
        return 1

    print("No unreferenced module-level symbols found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
