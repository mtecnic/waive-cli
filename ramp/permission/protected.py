"""Paths no tool may touch, in any mode.

Two tiers, one registry, consulted by every file tool and by the shell classifier so
`read_file .env` and `cat .env` give the same answer:

- **secret** -- read *and* write refused. `.env` files, ssh and gpg keys, cloud and
  registry credential files. A secret the model has read is a secret in the
  transcript, the archive and every later request.
- **guarded** -- write refused, read allowed. `.git/config` and hooks (a hook is code
  that runs on the next commit), ramp's own config and session database, shell startup
  files. `git remote -v` is a legitimate read; rewriting the hooks directory is not.

Rules cannot lift protection: it is checked before the permission manager ever sees
the request. Only `permission.unprotect` widens it, and `permission.protect` narrows
the world further. Symlinks are resolved before matching, so a link inside the
workspace pointing at `~/.ssh/id_rsa` is caught rather than trusted.

Modelled on hermes-agent `agent/file_safety.py` (the deny set) and Grok Build's
`permission/shell_access.rs` (the shell cannot bypass file rules).
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ramp.config.loader import default_home
from ramp.config.schema import DEFAULT_PROTECTED_GUARDED, DEFAULT_PROTECTED_SECRETS
from ramp.permission.rules import match_path
from ramp.util.fs import resolve_lenient

Tier = Literal["secret", "guarded"]
Mode = Literal["read", "write"]


@dataclass(frozen=True, slots=True)
class ProtectedPaths:
    """The expanded pattern sets. Frozen so a classifier may cache on it."""

    secret: tuple[str, ...]
    guarded: tuple[str, ...]
    exempt: tuple[str, ...]

    def classify(self, path: Path, *, workdir: Path) -> Tier | None:
        """Which tier ``path`` falls in, after resolving symlinks and ``..``."""
        resolved = resolve_lenient(Path(path).expanduser())
        candidates = _candidates(resolved, workdir)
        if any(_hits(c, pattern) for c in candidates for pattern in self.exempt):
            return None
        if any(_hits(c, pattern) for c in candidates for pattern in self.secret):
            return "secret"
        if any(_hits(c, pattern) for c in candidates for pattern in self.guarded):
            return "guarded"
        return None

    def refusal(self, path: Path, mode: Mode, *, workdir: Path) -> str | None:
        """A static sentence naming the tier and the way out, or None when allowed.

        Static, and with an alternative: a refusal with no shape to it produced
        twenty-five retries in a recorded session. The model deciding what to do
        next is the audience.
        """
        tier = self.classify(path, workdir=workdir)
        if tier == "secret":
            return (
                "that is a protected secrets file and is never read or written by a "
                "tool. Read the .example or .sample file for its shape, or ask the user "
                "for the value. (permission.unprotect widens this.)"
            )
        if tier == "guarded" and mode == "write":
            return (
                "that is a protected file -- git internals, ramp's own configuration, "
                "or a shell startup file -- and tools may read it but never write it. "
                "Tell the user what should change there. (permission.unprotect widens "
                "this.)"
            )
        return None

    def rg_excludes(self, root: Path) -> tuple[str, ...]:
        """``--glob`` arguments that keep secret *contents* out of a search under ``root``.

        Negations only. A positive ripgrep glob is a whitelist -- give it one and it
        searches nothing else -- so the exemptions cannot be re-included here; a
        `.env.example` is simply not searched either, and `read_file` still opens it.
        The caller appends these after the model's own glob, because later globs win.
        """
        globs: list[str] = []
        for pattern in self.secret:
            relative = _relative_glob(pattern, root)
            if relative is not None:
                globs.append(f"!{relative}")
        return tuple(globs)


def build(
    config: Any = None, *, home: Path | None = None, ramp_home: Path | None = None
) -> ProtectedPaths:
    """The registry for this process: defaults, widened and narrowed by config."""
    permission = getattr(config, "permission", None)
    protect: Sequence[str] = tuple(getattr(permission, "protect", ()) or ())
    unprotect: Sequence[str] = tuple(getattr(permission, "unprotect", ()) or ())
    home = (home or Path.home()).resolve()
    ramp_home = (ramp_home or default_home()).resolve()

    secret, exempt = _split(DEFAULT_PROTECTED_SECRETS)
    guarded, guarded_exempt = _split(DEFAULT_PROTECTED_GUARDED)
    return ProtectedPaths(
        secret=tuple(_expand(p, home, ramp_home) for p in (*secret, *protect)),
        guarded=tuple(_expand(p, home, ramp_home) for p in guarded),
        exempt=tuple(_expand(p, home, ramp_home) for p in (*exempt, *guarded_exempt, *unprotect)),
    )


def _split(patterns: Iterable[str]) -> tuple[list[str], list[str]]:
    """``!pattern`` entries are exemptions; the rest are the tier."""
    tier: list[str] = []
    exempt: list[str] = []
    for pattern in patterns:
        (exempt if pattern.startswith("!") else tier).append(pattern.lstrip("!"))
    return tier, exempt


def _expand(pattern: str, home: Path, ramp_home: Path) -> str:
    if pattern.startswith("~/"):
        return f"{home}/{pattern[2:]}"
    return pattern.replace("{ramp_home}", str(ramp_home))


def _candidates(resolved: Path, workdir: Path) -> tuple[str, ...]:
    """The absolute path and, when inside the workspace, the relative one too."""
    candidates = [str(resolved)]
    with contextlib.suppress(ValueError):
        candidates.append(str(resolved.relative_to(Path(workdir).resolve())))
    return tuple(candidates)


def _hits(candidate: str, pattern: str) -> bool:
    if match_path(candidate, pattern):
        return True
    # `dir/**` also protects the directory itself, so listing it is refused too.
    return pattern.endswith("/**") and candidate == pattern[:-3]


def _relative_glob(pattern: str, root: Path) -> str | None:
    """A pattern as ripgrep would need it under ``root``: relative, or None if it
    cannot apply there."""
    if pattern.startswith("**/"):
        return pattern[3:]
    if pattern.startswith("/"):
        prefix = f"{root.resolve()}/"
        if pattern.startswith(prefix):
            return pattern[len(prefix):]
        return None
    return pattern


__all__ = ["ProtectedPaths", "build"]
