#!/usr/bin/env python3
"""Report public methods that are wired up but never actually invoked.

`deadcode.py` finds symbols nothing *references*. That is not the same as nothing
*calling* them, and the difference is where three real defects hid:

* `RetryPolicy` was imported and re-exported by `ramp/error/__init__.py`, so it looked
  referenced. `RetryPolicy.execute` was called from nowhere, and `RATE_LIMIT`, `NETWORK`
  and `TIMEOUT` were classified as retryable and then ended the turn anyway.
* `Escalator` was constructed at four sites, handed a handler, given a modal in the TUI
  and a renderer in headless mode. `Escalator.ask` was called from nowhere, so five of
  its six `EscalationKind` members were unreachable.
* `prune_inbox` was written, documented in a neighbouring docstring as though it ran, and
  called from nowhere -- so `durable_inbox` grew for the life of the install.

Each of those read as working code to a reviewer, to `deadcode.py`, and to the person who
wrote the docstring saying it ran. A mechanism that is half-wired is worse than one that
is missing, because everyone downstream assumes it works.

The heuristic: a method defined on a class in `ramp/` whose name appears nowhere else as
a call. It is deliberately narrow -- methods only, not functions -- because a function
with no callers is what `deadcode.py` already reports.

Usage:  uv run python scripts/uncalled.py
"""

from __future__ import annotations

import argparse
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _display(path: Path) -> Path:
    """Repo-relative where possible, the path itself otherwise.

    `relative_to` raises on anything outside the package, which is every path a caller
    passes in from elsewhere.
    """
    try:
        return path.relative_to(ROOT)
    except ValueError:
        return path
PACKAGE = ROOT / "ramp"
SKIPPED = {PACKAGE / "skills"}

#: Methods whose caller cannot be seen by a textual scan. Each needs a reason: an
#: unexplained entry here is indistinguishable from a mechanism nobody wired up.
ALLOWED: dict[str, str] = {
    "run": "the ToolBase contract; invoked through the registry by name",
    "handle": "event-dispatch entry points, called from a match statement",
    "compose": "Textual calls this",
    "on_mount": "Textual calls this",
    "on_key": "Textual calls this",
    "render": "Textual calls this",
    "watch_highlighted": "Textual reactive callback",
    "check_fn": "a class attribute used as a probe, not called by name",
    "to_dict": "serialisation, often called via a comprehension on a base class",
    "from_dict": "classmethod constructor used through a base class",
    "to_openai": "called on a base-class reference",
    "to_archive": "called on a base-class reference",
    "from_archive": "classmethod constructor used through a base class",
}

#: Prefixes Textual dispatches by name. `action_undo` is named in a BINDINGS tuple and
#: `on_resize` is found by the event system, so neither appears in call position anywhere.
FRAMEWORK_PREFIXES = ("action_", "on_", "watch_", "validate_", "compute_")


#: Dunder and private names are out of scope: the first are called by the language, the
#: second are internal plumbing `deadcode.py` already covers.
def _interesting(name: str) -> bool:
    if name.startswith("_") or name in ALLOWED:
        return False
    return not name.startswith(FRAMEWORK_PREFIXES)


def _sources() -> list[Path]:
    return [
        path
        for path in sorted(PACKAGE.rglob("*.py"))
        if not any(parent in SKIPPED for parent in path.parents)
    ]


def _methods(paths: list[Path]) -> dict[str, list[tuple[Path, int, str]]]:
    found: dict[str, list[tuple[Path, int, str]]] = {}
    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for item in node.body:
                if not isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue
                if not _interesting(item.name):
                    continue
                # A decorated method is usually a property or an event handler, both of
                # which are read rather than called.
                if item.decorator_list:
                    continue
                found.setdefault(item.name, []).append(
                    (_display(path), item.lineno, node.name)
                )
    return found


def _used(paths: list[Path]) -> set[str]:
    """Every attribute name used anywhere -- called *or* referenced.

    A reference counts. `SessionActor` is handed `loop.run_turn` and calls it through
    `self._runner`, so the method is very much invoked while its name never appears in
    call position. Counting only calls reported 31 methods on a clean tree, nearly all of
    them false, which is a gate nobody would read twice.
    """
    names: set[str] = set()
    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                # `getattr(x, "reap")` and dispatch tables keyed by name.
                names.add(node.value)
    return names


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()

    paths = _sources()
    defined = _methods(paths)
    # Tests count as callers. A method exercised only by tests is a different smell --
    # `deadcode.py`'s territory -- and conflating the two makes both reports unreadable.
    used = _used(paths + sorted((ROOT / "tests").rglob("*.py")))

    uncalled = {
        name: sites
        for name, sites in defined.items()
        if sum(1 for n in used if n == name) == 0
    }
    if not uncalled:
        print("No wired-but-uncalled methods found.")
        return 0

    print("Methods defined but never called anywhere in ramp/:\n")
    for name, sites in sorted(uncalled.items()):
        print(f"  {name}")
        for path, line, owner in sites:
            print(f"      {path}:{line}  {owner}.{name}")
        print()
    print(
        f"{len(uncalled)} uncalled method(s). Either wire it up or delete it; if it is "
        "genuinely called from outside the package, record it in ALLOWED with the reason."
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
