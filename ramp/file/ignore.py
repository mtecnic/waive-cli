"""Workspace exclusions via .rampignore (absent from ARCH.md).

Keeps the agent out of directories it should not read or edit: vendored code, data
dumps, anything sensitive. Gitignore syntax, because that is what people already know
and most such directories are already listed there.

This is a guardrail, not a security boundary -- it stops the agent wandering into
places by accident. The permission system is what stops it deliberately.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path

IGNORE_FILE = ".rampignore"

# Applied even with no .rampignore present: these are never useful to read and
# routinely huge.
DEFAULT_PATTERNS = (
    ".git/",
    "node_modules/",
    "__pycache__/",
    "*.pyc",
    ".venv/",
    "venv/",
    ".mypy_cache/",
    ".pytest_cache/",
    ".ruff_cache/",
    "dist/",
    "build/",
    "*.egg-info/",
    ".DS_Store",
)


@dataclass(slots=True)
class IgnoreRules:
    patterns: list[str] = field(default_factory=list)
    negations: list[str] = field(default_factory=list)

    def matches(self, relative: str, is_dir: bool = False) -> bool:
        """Whether ``relative`` (a workspace-relative path) is excluded."""
        # removeprefix, not lstrip: lstrip takes a CHARACTER SET, so lstrip("./")
        # turns ".git/config" into "git/config" and the .git rule stops matching.
        candidate = relative.replace("\\", "/").removeprefix("./")
        if not candidate:
            return False

        # A later negation (!pattern) re-includes something an earlier rule excluded.
        if any(_match(candidate, p, is_dir) for p in self.negations):
            return False
        return any(_match(candidate, p, is_dir) for p in self.patterns)


def _match(path: str, pattern: str, is_dir: bool) -> bool:
    pattern = pattern.strip()
    if not pattern:
        return False

    directory_only = pattern.endswith("/")
    if directory_only:
        pattern = pattern.rstrip("/")

    segments = path.split("/")

    # A bare name matches at any depth, the way gitignore behaves.
    if "/" not in pattern:
        if directory_only:
            return any(fnmatch.fnmatch(s, pattern) for s in segments[:-1]) or (
                is_dir and fnmatch.fnmatch(segments[-1], pattern)
            )
        return any(fnmatch.fnmatch(s, pattern) for s in segments)

    anchored = pattern.lstrip("/")
    if fnmatch.fnmatch(path, anchored):
        return True
    # Match a directory prefix, so `src/vendor/` covers everything beneath it.
    return path.startswith(anchored.rstrip("*") .rstrip("/") + "/")


def load(root: Path) -> IgnoreRules:
    """Read .rampignore from ``root``, layered on top of the defaults."""
    rules = IgnoreRules(patterns=list(DEFAULT_PATTERNS))

    path = root / IGNORE_FILE
    if not path.is_file():
        return rules

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rules

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("!"):
            rules.negations.append(line[1:])
        else:
            rules.patterns.append(line)
    return rules
