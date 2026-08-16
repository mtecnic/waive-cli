"""Corrupt-config recovery.

A config file that fails to parse must not make ramp unstartable. The broken file is
moved aside with a timestamp so the user can recover their settings, and loading
proceeds with that layer empty.
"""

from __future__ import annotations

import time
from pathlib import Path

from ramp.util.log import get_logger

log = get_logger(__name__)


def backup_corrupt_file(path: Path) -> Path:
    """Move ``path`` aside to ``<name>.<timestamp>.bak`` and return the new location.

    Falls back to returning the original path if the move fails (read-only mount,
    permissions) -- recovery is best-effort and must never itself raise, or it would
    defeat the purpose.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = path.with_suffix(f"{path.suffix}.{stamp}.bak")

    counter = 1
    while backup.exists():
        backup = path.with_suffix(f"{path.suffix}.{stamp}-{counter}.bak")
        counter += 1

    try:
        path.rename(backup)
    except OSError as exc:
        log.warning("could not back up corrupt config %s: %s", path, exc)
        return path
    return backup
