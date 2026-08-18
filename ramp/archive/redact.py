"""Looking for credentials before they leave the machine.

Nothing like this existed. `terminal/env.py:is_secret()` matches variable *names*, to
keep them out of the shell state replayed to the model; this is the value-shaped
complement, for text that is about to be committed to a repo and pushed.

**It warns. It never blocks, and it never edits.** That is a deliberate choice, and it
means this is a sieve rather than a boundary. It will not catch: a token in a format it
has no pattern for, anything the model paraphrased or reflowed, a secret inside base64
or a diff, or a high-entropy string that simply looks like an identifier. Treat a clean
report as "nothing obvious", never as "safe to publish".

Two rules that are easy to get wrong and expensive to get wrong:

1. **A finding never carries the secret.** The warning is printed into the TUI, which
   makes it a message, which the *next* sync archives -- so an unmasked warning would
   archive the very thing it found.
2. **The report is not written into the archive repo.** A file naming where every
   credential lives, inside the repo you may one day make public, is worse than the
   original leak. It goes in the profile directory.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ramp.util.fs import atomic_write_bytes
from ramp.util.log import get_logger

log = get_logger(__name__)

# Deliberately high-confidence and shape-based. A looser pattern that fired on ordinary
# identifiers would be ignored within a day, which is worse than not having it.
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


@dataclass(slots=True)
class Finding:
    """Where something credential-shaped was seen. Never what it was."""

    rule: str
    session_id: str
    message_id: int
    masked: str

    def describe(self) -> str:
        return f"{self.rule}  session {self.session_id[:8]}  message {self.message_id}  {self.masked}"


def mask(value: str) -> str:
    """Enough to recognise it if you go looking; never enough to use."""
    if len(value) <= 8:
        return "…" * 3
    return f"{value[:4]}…{value[-2:]}"


def scan(text: str) -> list[tuple[str, str]]:
    """Rule names and masked excerpts for everything credential-shaped in ``text``."""
    if not text:
        return []
    found: list[tuple[str, str]] = []
    for name, pattern in RULES.items():
        for match in pattern.finditer(text):
            # A rule that captures the value itself reports that; the rest report the
            # whole match. Named groups let one rule offer two shapes.
            groups = [g for g in match.groups() if g]
            value = groups[0] if groups else match.group(0)
            found.append((name, mask(value)))
    return found


def scan_records(session_id: str, records: list[dict[str, Any]]) -> list[Finding]:
    """Scan archive records. Only the fields that carry free text."""
    findings: list[Finding] = []
    for record in records:
        blob = "\n".join(
            str(record.get(field) or "")
            for field in ("content", "reasoning")
        )
        for call in record.get("tool_calls") or []:
            function = call.get("function", {}) if isinstance(call, dict) else {}
            blob += "\n" + str(function.get("arguments") or "")

        for rule, masked in scan(blob):
            findings.append(
                Finding(
                    rule=rule,
                    session_id=session_id,
                    message_id=int(record.get("id") or 0),
                    masked=masked,
                )
            )
    return findings


def write_report(path: Path, findings: list[Finding]) -> None:
    """Save the findings outside the archive repo, readable only by the owner."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"findings": [asdict(f) for f in findings]}
    atomic_write_bytes(path, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))
    try:
        path.chmod(0o600)
    except OSError as exc:  # pragma: no cover - depends on the filesystem
        log.debug("could not restrict %s: %s", path, exc)
