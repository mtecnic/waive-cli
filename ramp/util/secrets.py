"""Credential-shaped text: recognise it, mask it, keep it out of logs.

One rule set, one home. The archive scanner (`ramp/archive/redact.py`) was the first
consumer and still imports these names; the log formatter is the second. They cannot
live in the archive module because `ramp.util.log` is imported by nearly everything,
including the archive, and a formatter that imported the archive would be a cycle at
import time.

Two guarantees the callers rely on:

- **Masking never leaves the value.** `mask` keeps four leading and two trailing
  characters of a long value, enough to recognise it in a report and not enough to use.
- **The pre-check is derived from the rules.** Every log line passes through `redact`,
  so the regexes run only when a literal anchor is present; a rule without an anchor in
  `LITERALS` would silently bypass the formatter, which is why a test asserts that every
  rule's fixture trips `might_contain`.

The rules are deliberately high-confidence and shape-based. A looser pattern that fired
on ordinary identifiers would be ignored within a day, which is worse than not having it.

The rule families follow Hermes Agent's `agent/redact.py`
(github.com/NousResearch/hermes-agent, MIT).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping

RULES: dict[str, re.Pattern[str]] = {
    "openai_key": re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"),
    "github_token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "google_key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    "private_key": re.compile(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----"),
    "jwt": re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+"),
    "url_credentials": re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]{6,}@"),
    # The loosest rule, and the only one that needs a second condition. Matching
    # `token = <20 chars>` alone fires on ordinary source -- `token = self._session_id`
    # is an assignment too. So the value must either be quoted, or contain a character
    # no identifier has. Unquoted env-style secrets are still caught, because a real
    # key carries a `-`, `/`, `+` or `=`; a Python attribute never does.
    "assignment": re.compile(
        r"(?i)\b(?:api[_-]?key|secret|token|password|passwd)\b\s*[:=]\s*"
        r"(?:[\"'](?P<quoted>[A-Za-z0-9/+_.=-]{20,})[\"']"
        r"|(?P<bare>[A-Za-z0-9_.]*[/+=-][A-Za-z0-9/+_.=-]{19,}))"
    ),
}

#: For tool results: everything but the loosest rule. `assignment` fires on ordinary
#: source (`token = self._session_id`) and a false positive there breaks the edit the
#: model is about to make; on a log line it costs nothing.
RESULT_RULES: dict[str, re.Pattern[str]] = {k: v for k, v in RULES.items() if k != "assignment"}

#: Lower-cased literal anchors, one or more per rule. `might_contain` is the cheap gate
#: in front of the regexes; keep this in step with RULES (a test enforces it).
LITERALS: tuple[str, ...] = (
    "sk-",
    "ghp_", "gho_", "ghu_", "ghs_", "ghr_",
    "akia",
    "aiza",
    "xox",
    "-----begin",
    "eyj",
    "://",
    "api_key", "api-key", "apikey", "secret", "token", "password", "passwd",
)

#: Values ramp itself was configured with -- provider keys, MCP server secrets -- masked
#: wherever they appear, whatever their shape. Populated at the composition root.
_KNOWN: set[str] = set()

#: A known value shorter than this is not masked: masking "abc" would turn ordinary
#: text into confetti, and a real credential is never that short.
MIN_KNOWN_LENGTH = 8


def mask(value: str) -> str:
    """Enough to recognise it if you go looking; never enough to use."""
    if len(value) <= 8:
        return "…" * 3
    return f"{value[:4]}…{value[-2:]}"


def might_contain(text: str) -> bool:
    """Whether any rule could match: a literal-anchor pre-check, no regex."""
    lowered = text.lower()
    return any(literal in lowered for literal in LITERALS)


def scan(text: str) -> list[tuple[str, str]]:
    """Rule names and masked excerpts for everything credential-shaped in ``text``."""
    if not text or not might_contain(text):
        return []
    found: list[tuple[str, str]] = []
    for name, pattern in RULES.items():
        for match in pattern.finditer(text):
            found.append((name, mask(_value_of(match))))
    return found


def add_known(values: Iterable[str | None]) -> None:
    """Register values that must be masked wherever they appear."""
    for value in values:
        if value and len(value) >= MIN_KNOWN_LENGTH:
            _KNOWN.add(value)


def clear_known() -> None:
    """Forget every registered value. Tests reset with this."""
    _KNOWN.clear()


def redact(
    text: str, *, rules: Mapping[str, re.Pattern[str]] = RULES, sentinel: bool = False
) -> str:
    """``text`` with known values and credential-shaped matches masked.

    ``sentinel`` replaces each value with ``«redacted:<rule>»`` instead of the
    recognisable head-and-tail mask: for tool results the model reads, a half-key it
    could copy back into a file is exactly what must not survive. Returns the same
    object when there is nothing to do, so a caller can test identity to know whether
    anything changed.
    """
    if not text:
        return text
    out = text
    for value in _KNOWN:
        if value in out:
            out = out.replace(value, "«redacted:known»" if sentinel else mask(value))
    if not might_contain(out):
        return out
    for name, pattern in rules.items():
        out = pattern.sub(_masker(name) if sentinel else _mask_match, out)
    return out


def _masker(rule: str) -> Callable[[re.Match[str]], str]:
    def replace(match: re.Match[str]) -> str:
        value = _value_of(match)
        return match.group(0).replace(value, f"«redacted:{rule}»")

    return replace


def _value_of(match: re.Match[str]) -> str:
    """The secret a match found: a captured group when the rule has one, else all of it."""
    groups = [g for g in match.groups() if g]
    return groups[0] if groups else match.group(0)


def _mask_match(match: re.Match[str]) -> str:
    value = _value_of(match)
    return match.group(0).replace(value, mask(value))


class RedactingFormatter(logging.Formatter):
    """A formatter, not a filter: the traceback text is formatted here too, and an
    httpx error carrying a URL with credentials lands in the traceback, not the
    message."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))
