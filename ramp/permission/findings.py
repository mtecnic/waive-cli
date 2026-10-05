"""The vocabulary a shell-risk verdict is written in.

Closed, static, harness-owned. A finding names a *kind* of risk and nothing else: not
the command, not an argument, not a path. The ask dialog and the audit record render
these descriptions, so a finding that carried attacker text would be a channel from the
model's tool call straight into the user's approval prompt. Grok Build makes the same
rule for its classifier findings
(`crates/codegen/xai-grok-workspace/src/permission/auto_mode/security_findings.rs`,
github.com/xai-org/grok-build, Apache-2.0); a test proves no
finding here ever contains a substring of the command it was raised for.

Lives in `permission/` so the manager can render a prompt without importing `tool/`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal


class FindingKind(StrEnum):
    DESTRUCTIVE = "destructive"
    PUBLISHES = "publishes"
    FETCHES_AND_EXECUTES = "fetches_and_executes"
    PROTECTED_PATH = "protected_path"
    ENV_INJECTION = "env_injection"
    OPAQUE_SHELL = "opaque_shell"


Policy = Literal["ask", "deny"]


@dataclass(frozen=True, slots=True, order=True)
class Finding:
    """One kind of risk, and whether it can be asked about or is refused outright.

    The deny tier exists for exactly one thing: pinned access to a protected path.
    Nothing lifts it -- not a rule, not a session grant, not `accept_findings`.
    """

    kind: FindingKind
    policy: Policy = "ask"


FINDING_DESCRIPTIONS: dict[FindingKind, str] = {
    FindingKind.DESTRUCTIVE: "a destructive or hard-to-undo command",
    FindingKind.PUBLISHES: "sends changes or data off this machine",
    FindingKind.FETCHES_AND_EXECUTES: "downloads content and runs it",
    FindingKind.PROTECTED_PATH: (
        "reads or writes a protected path (secrets, keys, git internals, ramp's own config)"
    ),
    FindingKind.ENV_INJECTION: "changes the environment or identity the command runs under",
    FindingKind.OPAQUE_SHELL: "runs shell text the classifier cannot see",
}


def kinds_of(findings: Iterable[Finding]) -> tuple[str, ...]:
    """The kind names, in the order given."""
    return tuple(f.kind.value for f in findings)


def render_glossary(findings: Iterable[Finding]) -> str:
    """One line per finding, for the ask dialog and the refusal text."""
    return "\n".join(
        f"- {f.kind.value}: {FINDING_DESCRIPTIONS[f.kind]}" for f in sorted(set(findings))
    )


__all__ = ["FINDING_DESCRIPTIONS", "Finding", "FindingKind", "Policy", "kinds_of", "render_glossary"]
