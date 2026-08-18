"""Profile system -- isolated environments (ARCH.md §8).

A profile scopes everything stateful: sessions database, skills, memory, cron jobs and
caches. Switching profiles gives a clean agent with its own history, which is what
makes "work" and "personal" or "experiment" separable.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ramp.config.loader import default_home

DEFAULT_PROFILE = "default"


@dataclass(frozen=True, slots=True)
class ProfilePaths:
    """Resolved on-disk locations for one profile."""

    name: str
    root: Path

    @property
    def config_file(self) -> Path:
        return self.root / "config.yaml"

    @property
    def sessions_db(self) -> Path:
        return self.root / "sessions.db"

    @property
    def memory_dir(self) -> Path:
        return self.root / "memory"

    @property
    def skills_dir(self) -> Path:
        return self.root / "skills"

    @property
    def cron_dir(self) -> Path:
        return self.root / "cron"

    @property
    def archive_dir(self) -> Path:
        """Archive bookkeeping. The repo itself lives outside the profile.

        The secret-scan report goes here rather than in the repo: a file naming where
        every credential is, inside the repo you may one day publish, is worse than the
        original leak.
        """
        return self.root / "archive"

    @property
    def mcp_file(self) -> Path:
        return self.root / "mcp_servers.yaml"

    @property
    def cache_dir(self) -> Path:
        return self.root / "cache"

    @property
    def checkpoint_dir(self) -> Path:
        return self.root / "checkpoints"

    def all_dirs(self) -> tuple[Path, ...]:
        return (
            self.root,
            self.memory_dir,
            self.skills_dir,
            self.cron_dir,
            self.cache_dir,
            self.checkpoint_dir,
            self.archive_dir,
        )


def profile_paths(name: str = DEFAULT_PROFILE, home: Path | None = None) -> ProfilePaths:
    root = (home or default_home()) / "profiles" / name
    return ProfilePaths(name=name, root=root)


def ensure_profile(name: str = DEFAULT_PROFILE, home: Path | None = None) -> ProfilePaths:
    """Create the profile's directory tree if absent and return its paths."""
    paths = profile_paths(name, home)
    for directory in paths.all_dirs():
        directory.mkdir(parents=True, exist_ok=True)
    return paths


def list_profiles(home: Path | None = None) -> list[str]:
    """Names of all profiles that exist on disk, sorted, default first if present."""
    root = (home or default_home()) / "profiles"
    if not root.is_dir():
        return []
    names = sorted(p.name for p in root.iterdir() if p.is_dir())
    if DEFAULT_PROFILE in names:
        names.remove(DEFAULT_PROFILE)
        names.insert(0, DEFAULT_PROFILE)
    return names
