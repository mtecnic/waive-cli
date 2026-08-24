"""Running git, and knowing whether it worked.

Three near-identical helpers already existed before this one -- in `agent/worktree.py`,
`agent/checkpoint.py` and `context/workspace.py` -- and they disagree on purpose:
a checkpoint returns ``None`` when git is unavailable, because not being in a repo is
normal there, while a worktree raises, because a silent failure means writing to the
wrong tree. That split is deliberate and documented.

What was not deliberate was having the *subprocess* half written out four times. This is
that half, once. See `ramp/util/proc.py` for the same argument about a helper that had
drifted into four copies with six call sites missing it entirely.

This one raises. Anything driving a repo the user pushes needs git's own stderr in the
message -- "Permission denied (publickey)" and "rejected: non-fast-forward" are the two
failures you will actually hit, and neither is guessable from an exit code.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path

from ramp.util import install
from ramp.util.log import get_logger
from ramp.util.proc import release

log = get_logger(__name__)

GIT_TIMEOUT = 60.0

# git must never stop to ask for a password. With an https remote and no credential
# helper it will otherwise block on a terminal prompt that nobody can see -- in the TUI
# that is a frozen interface for the whole timeout with no indication why. Failing fast
# turns the worst failure mode here into a one-line message.
NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "SSH_ASKPASS": ""}


class GitError(RuntimeError):
    """A git command failed. The message carries git's own stderr."""


async def run_git(
    cwd: Path,
    *args: str,
    env: dict[str, str] | None = None,
    timeout: float = GIT_TIMEOUT,
    stdin: bytes | None = None,
) -> str:
    """Run one git command in ``cwd`` and return its stdout.

    ``stdin`` feeds a payload to commands that read one -- ``git apply -`` is the reason
    it exists. Raises ``GitError`` for a missing git, a timeout, or any non-zero exit.
    """
    try:
        process = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(cwd),
            *args,
            stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, **NO_PROMPT, **(env or {})},
            # Invariant 5, and this is the site where its absence bit: `run_git`
            # kills only on TimeoutError, so a cancelled `git apply -` was neither
            # killed nor group-killed. It ran to completion and landed a patch for
            # a delegation the user had just abandoned.
            start_new_session=True,
        )
    except (OSError, FileNotFoundError) as exc:
        raise GitError(install.missing_program("git", "this operation")) from exc

    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(stdin), timeout=timeout
        )
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise GitError(f"git {args[0]} timed out after {timeout:.0f}s") from exc
    finally:
        release(process)

    if process.returncode != 0:
        detail = stderr.decode("utf-8", "replace").strip()[:400]
        raise GitError(f"git {' '.join(args)} failed: {detail}")
    return stdout.decode("utf-8", "replace")


async def is_repo(root: Path) -> bool:
    try:
        return (await run_git(root, "rev-parse", "--is-inside-work-tree")).strip() == "true"
    except GitError:
        return False
