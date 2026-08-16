"""Shell environment persistence (ARCH.md §7).

Commands run in separate subprocesses, so ``cd``, ``export`` and an activated
virtualenv would normally evaporate between calls -- which is maddening in practice:
the agent activates a venv, then the next command cannot find the interpreter.

The approach avoids a PTY entirely. Each command is wrapped so that after it finishes
the shell dumps its own environment and cwd to a side file; the next command replays
that dump before running. Simple, portable, and it survives the subprocess boundary.

Secrets are filtered out of the captured state. Environment often holds API keys, and
the captured state is surfaced in the transcript and can reach the model's context.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

# Variables that are process-specific and must not be replayed into a new shell.
_NEVER_REPLAY = frozenset(
    {
        "_", "SHLVL", "PWD", "OLDPWD", "PPID", "BASHPID", "RANDOM", "SECONDS",
        "LINENO", "BASH_ARGC", "BASH_ARGV", "BASH_SOURCE", "BASH_LINENO",
        "FUNCNAME", "PIPESTATUS", "SHELLOPTS", "BASHOPTS", "EUID", "UID", "PS1",
    }
)

# Names whose values look like credentials. Matched case-insensitively.
_SECRET_PATTERN = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|PRIVATE|SESSION_ID)",
    re.IGNORECASE,
)

_DUMP_MARKER = "__RAMP_ENV_DUMP__"


def is_secret(name: str) -> bool:
    return bool(_SECRET_PATTERN.search(name))


@dataclass(slots=True)
class ShellState:
    """Environment carried between commands in one session."""

    cwd: str | None = None
    variables: dict[str, str] = field(default_factory=dict)

    def prelude(self) -> str:
        """Shell snippet that restores this state. Empty when there is nothing to restore."""
        lines: list[str] = []
        if self.cwd:
            lines.append(f"cd {shlex.quote(self.cwd)} 2>/dev/null || true")
        for name, value in sorted(self.variables.items()):
            lines.append(f"export {name}={shlex.quote(value)}")
        return "\n".join(lines)

    def update_from_dump(self, dump: str, workdir: Path) -> None:
        """Absorb a dump produced by :func:`dump_suffix`."""
        seen_cwd: str | None = None
        variables: dict[str, str] = {}

        for line in dump.splitlines():
            if line.startswith("CWD="):
                seen_cwd = line[4:].strip()
                continue
            name, sep, value = line.partition("=")
            if not sep or not _is_valid_name(name):
                continue
            if name in _NEVER_REPLAY or is_secret(name):
                continue
            variables[name] = value

        if seen_cwd:
            self.cwd = seen_cwd
        elif self.cwd is None:
            self.cwd = str(workdir)

        # Replace rather than merge: a variable the user unset should not persist.
        self.variables = variables

    def snapshot(self) -> dict[str, str]:
        return dict(self.variables)


def dump_suffix(dump_path: Path) -> str:
    """Shell snippet appended after the command to capture the resulting state.

    Runs unconditionally via a subshell so a non-zero exit from the user's command is
    still preserved and returned -- capturing state must not change the exit code.

    Multi-line values are skipped: they cannot be represented one-per-line and are
    almost never something the agent needs carried forward.
    """
    quoted = shlex.quote(str(dump_path))
    return f"""
__ramp_status=$?
{{
  echo "CWD=$PWD"
  while IFS='=' read -r __ramp_k __ramp_v; do
    case "$__ramp_v" in
      *$'\\n'*) continue ;;
    esac
    printf '%s=%s\\n' "$__ramp_k" "$__ramp_v"
  done < <(env)
}} > {quoted} 2>/dev/null || true
exit $__ramp_status
"""


def build_script(command: str, state: ShellState, dump_path: Path) -> str:
    """Wrap ``command`` with state restore before and state capture after."""
    prelude = state.prelude()
    parts = ["set +e"]
    if prelude:
        parts.append(prelude)
    parts.append(command)
    parts.append(dump_suffix(dump_path))
    return "\n".join(parts)


def _is_valid_name(name: str) -> bool:
    return bool(name) and (name[0].isalpha() or name[0] == "_") and all(
        ch.isalnum() or ch == "_" for ch in name
    )


__all__ = ["ShellState", "build_script", "dump_suffix", "is_secret"]
