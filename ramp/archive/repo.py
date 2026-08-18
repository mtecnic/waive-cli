"""The git side of the archive.

Deliberately conservative: it initialises, commits and pushes, and does nothing else.
No rebase, no force, no merge. An archive is append-only history, and a tool that
quietly rewrote it would defeat the point of keeping one.

Two failures are the ones that actually happen, and both are handled rather than
guessed at. A push can be rejected -- wrong credentials, or the remote has commits this
clone does not -- and that must never break the session that triggered it; the commit
stays local and the next sync retries. And git can *hang* asking for a password, which
``ramp.util.git.NO_PROMPT`` turns into an immediate error.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from ramp.config.schema import ArchiveConfig
from ramp.util.git import GitError, run_git
from ramp.util.log import get_logger

log = get_logger(__name__)

# Two ramp processes in one profile collide on .git/index.lock. Serialising in-process
# covers the common case (a TUI plus its own background flush); the retry covers a
# second process. Beyond that it defers to the next sync, which is safe because the
# export is idempotent under the cursor.
_LOCK = asyncio.Lock()
LOCK_RETRY_SECONDS = 2.0

_AUTHOR = re.compile(r"^\s*(?P<name>.*?)\s*<(?P<email>[^>]*)>\s*$")


def _identity(author: str) -> tuple[str, str]:
    match = _AUTHOR.match(author)
    if match:
        return match.group("name") or "ramp", match.group("email") or "ramp@localhost"
    return author or "ramp", "ramp@localhost"


def mask_remote(remote: str) -> str:
    """Hide anything credential-shaped in a remote before printing it."""
    return re.sub(r"//[^/@\s]+@", "//***@", remote)


class ArchiveRepo:
    """The archive directory, as a git repository."""

    def __init__(self, config: ArchiveConfig) -> None:
        self.config = config
        self.root = Path(config.path).expanduser()

    async def exists(self) -> bool:
        return (self.root / ".git").exists()

    async def ensure(self) -> bool:
        """Create the repo if it is not there. Returns True if it created one."""
        from ramp.archive.format import GITIGNORE, README

        if await self.exists():
            return False

        self.root.mkdir(parents=True, exist_ok=True)
        try:
            await run_git(self.root, "init", "-b", self.config.branch)
        except GitError:
            # git < 2.28 has no -b. Set the branch after the fact.
            await run_git(self.root, "init")
            await run_git(
                self.root, "symbolic-ref", "HEAD", f"refs/heads/{self.config.branch}"
            )

        (self.root / "README.md").write_text(README, encoding="utf-8")
        (self.root / ".gitignore").write_text(GITIGNORE, encoding="utf-8")
        log.info("created the archive repo at %s", self.root)
        return True

    async def is_dirty(self) -> bool:
        return bool((await run_git(self.root, "status", "--porcelain")).strip())

    async def commit(self, subject: str, body: str = "") -> str:
        """Stage everything and commit. Returns the short sha, or "" if nothing changed.

        The identity is passed per-invocation rather than configured, so the archive
        never depends on -- or modifies -- the user's global git setup. Committing in a
        repo with no identity otherwise fails with a famously unhelpful error.
        """
        name, email = _identity(self.config.author)

        async with _LOCK:
            for attempt in (1, 2):
                try:
                    await run_git(self.root, "add", "-A", "--", ".")
                    if not await self.is_dirty():
                        return ""
                    # -m twice, as argv. Session titles are model-generated and must
                    # never reach a shell.
                    args = ["-c", f"user.name={name}", "-c", f"user.email={email}",
                            "commit", "-m", subject]
                    if body:
                        args += ["-m", body]
                    await run_git(self.root, *args)
                    break
                except GitError as exc:
                    if attempt == 1 and "index.lock" in str(exc):
                        log.info("archive index is locked; retrying once")
                        await asyncio.sleep(LOCK_RETRY_SECONDS)
                        continue
                    raise

        return (await run_git(self.root, "rev-parse", "--short", "HEAD")).strip()

    async def ensure_remote(self) -> None:
        """Point `origin` at the configured remote, if it is not set already.

        An existing `origin` with a different URL is left alone and reported: silently
        repointing the remote of a repo full of someone's history is not a decision a
        tool should make.
        """
        if not self.config.remote:
            return
        try:
            current = (await run_git(self.root, "remote", "get-url", "origin")).strip()
        except GitError:
            await run_git(self.root, "remote", "add", "origin", self.config.remote)
            return

        if current != self.config.remote:
            log.warning(
                "archive remote 'origin' is %s, not the configured %s; leaving it alone",
                mask_remote(current),
                mask_remote(self.config.remote),
            )

    async def push(self) -> None:
        """Push the branch. Raises GitError, which every caller is expected to catch."""
        await self.ensure_remote()
        async with _LOCK:
            try:
                await run_git(self.root, "push", "origin", self.config.branch)
            except GitError as exc:
                if "no upstream" in str(exc) or "does not appear" in str(exc):
                    raise
                # First push of a new branch.
                await run_git(
                    self.root, "push", "--set-upstream", "origin", self.config.branch
                )

    async def head(self) -> str:
        try:
            return (await run_git(self.root, "rev-parse", "--short", "HEAD")).strip()
        except GitError:
            return ""
