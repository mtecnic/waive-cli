"""Looking for credentials before they leave the machine.

Nothing like this existed. `terminal/env.py:is_secret()` matches variable *names*, to
keep them out of the shell state replayed to the model; this is the value-shaped
complement, for text that is about to be committed to a repo and pushed.

**It warns. It never blocks, and it never edits.** That is a deliberate choice, and it
means this is a sieve rather than a boundary. It will not catch: a token in a format it
has no pattern for, anything the model paraphrased or reflowed, a secret inside base64
or a diff, or a high-entropy string that simply looks like an identifier. Treat a clean
report as "nothing obvious", never as "safe to publish".

The rules themselves live in `ramp/util/secrets.py`, because the log formatter needs
them too and this module cannot be imported from `ramp.util.log` without a cycle. This
module is a consumer: it imports the rules, it does not copy them.

Two rules that are easy to get wrong and expensive to get wrong:

1. **A finding never carries the secret.** The warning is printed into the TUI, which
   makes it a message, which the *next* sync archives -- so an unmasked warning would
   archive the very thing it found.
2. **The report is not written into the archive repo.** A file naming where every
   credential lives, inside the repo you may one day make public, is worse than the
   original leak. It goes in the profile directory.

The redaction rules follow Hermes Agent's `agent/redact.py`
(github.com/NousResearch/hermes-agent, MIT); the rules themselves live in
`ramp/util/secrets.py`.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ramp.util.fs import atomic_write_bytes
from ramp.util.log import get_logger
from ramp.util.secrets import RULES, mask, scan

__all__ = ["RULES", "Finding", "mask", "scan", "scan_records", "write_report"]

log = get_logger(__name__)

@dataclass(slots=True)
class Finding:
    """Where something credential-shaped was seen. Never what it was."""

    rule: str
    session_id: str
    message_id: int
    masked: str

    def describe(self) -> str:
        return f"{self.rule}  session {self.session_id[:8]}  message {self.message_id}  {self.masked}"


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
