"""Wildcard permission rules (ARCH.md §9).

A rule matches an ``(action, resource)`` pair. When several match, the most *specific*
pattern wins rather than the first or last declared -- so a broad ``**/*.py: auto``
does not defeat a narrow ``.env*: deny``.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path

from ramp.config.schema import PermissionPolicy


@dataclass(frozen=True, slots=True)
class PermissionRule:
    action: str
    policy: PermissionPolicy
    path_pattern: str | None = None

    def matches(self, action: str, resource: str | None) -> bool:
        if self.action != action and self.action != "*":
            return False
        if self.path_pattern is None:
            return True
        if resource is None:
            return False
        return _match_path(resource, self.path_pattern)

    @property
    def specificity(self) -> tuple[int, int, int]:
        """Sort key: more specific rules sort higher.

        Ordered by (has a path pattern, pattern literal length, exact action). Literal
        length is a decent proxy for specificity because wildcards contribute nothing
        to it, so ``src/api/*.py`` outranks ``**/*.py``.
        """
        pattern = self.path_pattern or ""
        literal = sum(1 for ch in pattern if ch not in "*?[]")
        return (1 if self.path_pattern else 0, literal, 0 if self.action == "*" else 1)


def _match_path(resource: str, pattern: str) -> bool:
    """Glob match that behaves the way people expect for ``**``.

    ``fnmatch`` treats ``*`` as matching separators too, so ``**/`` prefixes are
    stripped and the tail is matched against both the full path and the basename.
    """
    path = str(resource)

    if fnmatch(path, pattern):
        return True

    if pattern.startswith("**/"):
        tail = pattern[3:]
        if fnmatch(path, tail) or fnmatch(Path(path).name, tail):
            return True
        # Also match the tail against any suffix of the path.
        parts = Path(path).parts
        for index in range(len(parts)):
            if fnmatch(str(Path(*parts[index:])), tail):
                return True

    return False


class RuleSet:
    """An ordered collection of rules, queried most-specific-first."""

    def __init__(self, rules: list[PermissionRule] | None = None) -> None:
        self._rules = sorted(rules or [], key=lambda r: r.specificity, reverse=True)

    @property
    def rules(self) -> list[PermissionRule]:
        return list(self._rules)

    def add(self, rule: PermissionRule) -> None:
        self._rules.append(rule)
        self._rules.sort(key=lambda r: r.specificity, reverse=True)

    def match(self, action: str, resource: str | None) -> PermissionRule | None:
        for rule in self._rules:
            if rule.matches(action, resource):
                return rule
        return None
